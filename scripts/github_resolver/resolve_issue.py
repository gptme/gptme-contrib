"""GitHub issue-resolver orchestrator.

Opt-in companion to `scripts/github_hygiene/issue_hygiene.py`. Triggered by a
`gptme-resolve` label or a `/gptme-resolve` comment from a trusted author,
this script:

1. Reads the issue body + metadata.
2. Runs `gptme` with a narrow resolver prompt in the checked-out repo.
3. Parses gptme's trailing `RESOLVER_STATUS:` marker.
4. If gptme reported changes AND git detects modified/untracked files, pushes
   an attempt branch and opens a DRAFT PR linked to the issue.
5. If gptme reported `no_changes` OR there is nothing to commit, pushes any
   partial attempt branch (if there are uncommitted changes) and posts a
   failure explanation comment on the issue.

Phase-1 safety invariants:

- Always DRAFT PRs. Never auto-merge.
- Never close the source issue.
- Branch name is derived from the issue number and is stable across
  re-triggers (`gptme-resolver/issue-<N>`).
- Idempotent: re-triggering overwrites the attempt branch with the new state.

The orchestrator is intentionally separate from `gptme` itself so the action
stays debuggable offline (unit tests can stub `run_gptme` and `git_*`).

Usage (inside the workflow):

    python scripts/github_resolver/resolve_issue.py \\
        --repo "$GITHUB_REPOSITORY" \\
        --issue "$ISSUE_NUMBER" \\
        --output-dir output

Environment:
    GH_TOKEN     — token with `contents: write` + `pull-requests: write` scopes
    GPTME_MODEL  — optional model override
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

# Make the sibling `github_actions_common` package importable when the script
# is run directly inside the Action workflow (no editable install).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from github_actions_common import (  # noqa: E402
    Issue,
    fetch_issue,
    gh,
    post_issue_comment,
    write_output,
)

MARKER_COMMENT = "<!-- gptme-issue-resolver: v1 -->"
STATUS_RE = re.compile(r"^RESOLVER_STATUS:\s*(changes|no_changes)\s*$", re.MULTILINE)
SUMMARY_RE = re.compile(r"^RESOLVER_SUMMARY:\s*(.+?)\s*$", re.MULTILINE)
REASON_RE = re.compile(r"^RESOLVER_REASON:\s*(.+?)\s*$", re.MULTILINE)
BRANCH_PREFIX = "gptme-resolver/issue-"
RESOLVER_TOOL_ALLOWLIST = "read,save,patch,shell"
READONLY_GIT_SUBCOMMANDS = (
    "blame",
    "cat-file",
    "describe",
    "diff",
    "grep",
    "log",
    "ls-files",
    "rev-parse",
    "show",
    "status",
    "symbolic-ref",
)
BLOCKED_AGENT_ENV_VARS = (
    "GH_ENTERPRISE_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GIT_ASKPASS",
    "GIT_SSH_COMMAND",
    "SSH_AUTH_SOCK",
)


@dataclass
class ResolverOutcome:
    status: str  # "changes" | "no_changes" | "error"
    summary: str
    branch: str | None
    pr_url: str | None


@dataclass(frozen=True)
class RepoState:
    head: str
    branch: str | None


def git(args: list[str], *, check: bool = True, cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", *args], capture_output=True, text=True, check=check, cwd=cwd
    )
    return result.stdout


def render_prompt(template: str, *, repo: str, issue: Issue) -> str:
    labels_block = ", ".join(issue.labels) or "(none)"
    return template.format(
        repo=repo,
        issue_number=issue.number,
        issue_title=issue.title,
        issue_author=issue.author,
        issue_labels=labels_block,
        issue_body=issue.body or "(empty body)",
    )


def run_gptme(
    prompt: str, *, model: str | None = None, workdir: Path
) -> tuple[str, str]:
    """Invoke gptme non-interactively. Fail soft: return (stdout, stderr)."""
    cmd = [
        "gptme",
        "--non-interactive",
        "--no-confirm",
        "--tools",
        RESOLVER_TOOL_ALLOWLIST,
    ]
    if model:
        cmd.extend(["--model", model])
    cmd.append("-")
    try:
        with tempfile.TemporaryDirectory(prefix="gptme-resolver-shims-") as shim_dir:
            shim_path = Path(shim_dir)
            write_resolver_command_shims(shim_path)
            result = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                check=False,
                cwd=workdir,
                env=build_agent_env(os.environ, shim_path),
            )
    except FileNotFoundError:
        msg = "gptme not found on PATH; skipping resolver.\n"
        sys.stderr.write(msg)
        return "", msg
    if result.returncode != 0:
        sys.stderr.write(f"gptme failed (rc={result.returncode}):\n{result.stderr}\n")
    return result.stdout, result.stderr


def parse_status(gptme_output: str) -> tuple[str, str]:
    """Return (status, message).

    status in {"changes", "no_changes", "error"}
    message is the SUMMARY (on changes) or REASON (on no_changes). On missing
    marker, status is "error" and message is a short explanation.
    """
    match = STATUS_RE.search(gptme_output)
    if not match:
        return "error", "gptme produced no RESOLVER_STATUS marker"
    status = match.group(1)
    if status == "changes":
        m = SUMMARY_RE.search(gptme_output)
        return "changes", (m.group(1).strip() if m else "(no summary provided)")
    m = REASON_RE.search(gptme_output)
    return "no_changes", (m.group(1).strip() if m else "(no reason provided)")


_ERROR_RE = re.compile(
    r"Error during execution:\s*(.+)",
    re.MULTILINE,
)

_WRITE_TOOL_ERROR_RE = re.compile(
    r"Error during execution:\s*(?:Patch failed|save failed)",
    re.MULTILINE | re.IGNORECASE,
)

_WRITE_TOOL_RE = re.compile(
    r"^\s*```(?:patch|save)\s",
    re.MULTILINE,
)


def extract_tool_errors(gptme_output: str) -> list[str]:
    """Extract tool execution errors from gptme's stdout log.

    gptme emits ``System: Error during execution: <description>`` when a tool
    call raises.  The model often ignores these and hallucinates success.  This
    helper surfaces the raw failure evidence for the orchestrator's error
    message so a human reviewing the issue comment sees actionable diagnostics
    without downloading the session artifact.
    """
    errors = _ERROR_RE.findall(gptme_output)
    # Deduplicate while preserving order (same error repeated N times).
    seen: set[str] = set()
    unique: list[str] = []
    for e in errors:
        line = e.strip()
        if line not in seen:
            seen.add(line)
            unique.append(line)
    return unique


def count_tool_errors(gptme_output: str) -> int:
    """Count raw (possibly repeated) write-tool errors in gptme's stdout log.

    Unlike :func:`extract_tool_errors`, this does NOT deduplicate — two identical
    ``Error during execution: Patch failed`` lines count as two errors.  This is
    the right operand to compare against :func:`count_write_tool_calls` to decide
    whether ALL write calls failed, because gptme emits one error line per failing
    tool invocation even when the error message is identical.

    Only write-tool errors (Patch failed / save failed) are counted.  Unrelated
    tool errors (e.g. a shell command that failed) are intentionally excluded so
    that a session with one successful patch and one incidental non-write error
    does not incorrectly trigger the reclassification guard.
    """
    return len(_WRITE_TOOL_ERROR_RE.findall(gptme_output))


def count_write_tool_calls(gptme_output: str) -> int:
    """Count patch/save tool invocations in gptme's stdout log.

    Each ``\\`\\`\\`patch`` or ``\\`\\`\\`save`` block in the model output represents
    one write tool call.  Used together with :func:`count_tool_errors` to
    determine whether *all* writes failed — for example when a submodule bump
    makes the worktree dirty but every actual patch errored.
    """
    return len(_WRITE_TOOL_RE.findall(gptme_output))


def _exclude_pathspecs(
    cwd: Path, exclude: Sequence[str], *, negative: bool = True
) -> list[str]:
    """Return literal, repository-rooted pathspecs for excluded paths.

    Use positive specs when unstaging the excluded entries, negative specs
    when selecting everything else.

    Entries outside the worktree are skipped: they cannot be staged there, so
    excluding them would only make git error out on an unmatched pathspec.
    """
    specs: list[str] = []
    root = Path(
        git(["rev-parse", "--show-toplevel"], cwd=cwd).removesuffix("\n")
    ).resolve()
    magic = "top,literal,exclude" if negative else "top,literal"
    for raw in exclude:
        # Git tracks the final symlink, while output writes follow it. Exclude
        # both the entry and its destination when they are in this worktree.
        path = Path(raw).absolute()
        for candidate in (path.parent.resolve() / path.name, path.resolve()):
            try:
                rel = candidate.relative_to(root)
            except ValueError:
                continue
            spec = f":({magic}){rel.as_posix()}"
            if spec not in specs:
                specs.append(spec)
    return specs


def has_git_changes(cwd: Path, *, exclude: Sequence[str] = ()) -> bool:
    """Whether the worktree has changes, ignoring paths matched by *exclude*.

    The resolver's own ``--output-dir`` usually lives inside the target
    worktree (the workflow runs from ``$GITHUB_WORKSPACE`` with
    ``--output-dir output``). Its logs must not count as agent work: a
    log-only dirty worktree reported a "preserved attempt" branch whose entire
    content was the resolver's own artifacts.
    """
    args = ["status", "--porcelain"]
    specs = _exclude_pathspecs(cwd, exclude)
    if specs:
        args += ["--", ":/", *specs]
    out = git(args, cwd=cwd)
    return bool(out.strip())


def current_branch(cwd: Path) -> str | None:
    out = git(["symbolic-ref", "--quiet", "--short", "HEAD"], check=False, cwd=cwd)
    branch = out.strip()
    return branch or None


def capture_repo_state(cwd: Path) -> RepoState:
    return RepoState(
        head=git(["rev-parse", "HEAD"], cwd=cwd).strip(),
        branch=current_branch(cwd),
    )


def detect_repo_state_violation(before: RepoState, cwd: Path) -> str | None:
    after = capture_repo_state(cwd)
    violations: list[str] = []
    if after.branch != before.branch:
        before_branch = before.branch or "(detached HEAD)"
        after_branch = after.branch or "(detached HEAD)"
        violations.append(f"branch changed from {before_branch} to {after_branch}")
    if after.head != before.head:
        branch_desc = after.branch or before.branch or "(detached HEAD)"
        violations.append(
            f"HEAD moved from {before.head[:12]} to {after.head[:12]} on {branch_desc}"
        )
    if not violations:
        return None
    return (
        "gptme mutated git state directly ("
        + "; ".join(violations)
        + "). The resolver agent must leave branch and history changes to the orchestrator."
    )


def branch_for_issue(issue_number: int) -> str:
    return f"{BRANCH_PREFIX}{issue_number}"


def build_agent_env(
    base_env: os._Environ[str] | dict[str, str], shim_dir: Path
) -> dict[str, str]:
    env = dict(base_env)
    for key in BLOCKED_AGENT_ENV_VARS:
        env.pop(key, None)
    path_parts = [str(shim_dir)]
    if env.get("PATH"):
        path_parts.append(env["PATH"])
    env["PATH"] = os.pathsep.join(path_parts)
    return env


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def write_resolver_command_shims(shim_dir: Path) -> None:
    real_git = shutil.which("git")
    if not real_git:
        raise FileNotFoundError("git not found on PATH")
    allowed_subcommands = "|".join(READONLY_GIT_SUBCOMMANDS)
    _write_executable(
        shim_dir / "git",
        f"""#!/bin/sh
set -eu
# Find the real subcommand by skipping any global flags that appear before it.
# Single-arg flags (--no-pager, --bare, -P, etc.) are skipped as-is.
# Two-arg flags (-C <path>, -c <key=val>, --git-dir <path>, --work-tree <path>)
# consume the following token as their value.
subcmd=""
skip_next=0
for arg in "$@"; do
  if [ "$skip_next" -eq 1 ]; then
    skip_next=0
    continue
  fi
  case "$arg" in
    -C|-c|--git-dir|--work-tree|--namespace|--super-prefix|--exec-path)
      skip_next=1
      continue
      ;;
    --*|-*)
      continue
      ;;
    *)
      subcmd="$arg"
      break
      ;;
  esac
done
case "$subcmd" in
  {allowed_subcommands})
    exec {real_git} "$@"
    ;;
  *)
    echo "gptme resolver blocked direct git command: git ${{subcmd:-<none>}}" >&2
    exit 1
    ;;
esac
""",
    )
    _write_executable(
        shim_dir / "gh",
        """#!/bin/sh
echo "gptme resolver blocked direct GitHub CLI usage; the orchestrator owns PR and comment actions." >&2
exit 1
""",
    )


def github_push_url(repo: str, auth_token: str) -> str:
    return f"https://x-access-token:{quote(auth_token, safe='')}@github.com/{repo}.git"


def remote_branch_exists(
    cwd: Path,
    branch: str,
    *,
    remote_url: str | None = None,
) -> bool:
    """Return True if *branch* already exists on the remote.

    Uses the explicit *remote_url* when given (token-authenticated CI path),
    otherwise queries the ``origin`` remote.  The check is done with
    ``git ls-remote --heads`` which works without a configured remote name.
    """
    remote = remote_url or "origin"
    output = git(["ls-remote", "--heads", remote, branch], cwd=cwd)
    return bool(output.strip())


def push_branch(
    cwd: Path,
    branch: str,
    *,
    repo: str | None = None,
    auth_token: str | None = None,
) -> None:
    if auth_token and repo:
        push_url = github_push_url(repo, auth_token)
        # ``--force-with-lease`` requires a remote tracking ref to compare
        # against.  When pushing via an explicit URL (no named remote) the
        # tracking ref is never updated, so a re-trigger run always sees a
        # "stale" ref and is rejected.  Use plain ``--force`` for the URL
        # path: the resolver branch is exclusively owned by the resolver
        # workflow and concurrent runs are serialised by the caller's
        # ``concurrency`` group, so ``--force`` is safe for both new
        # branches and re-trigger pushes.
        git(
            [
                "-c",
                "core.hooksPath=/dev/null",
                "push",
                "--force",
                push_url,
                f"HEAD:refs/heads/{branch}",
            ],
            cwd=cwd,
        )
        return
    # Named-remote path (local / non-CI use): --force-with-lease works
    # correctly because git can track the remote ref via origin.
    exists = remote_branch_exists(cwd, branch)
    if exists:
        git(
            [
                "-c",
                "core.hooksPath=/dev/null",
                "push",
                "--force-with-lease",
                "origin",
                branch,
            ],
            cwd=cwd,
        )
    else:
        git(["-c", "core.hooksPath=/dev/null", "push", "-u", "origin", branch], cwd=cwd)


def commit_and_push(
    cwd: Path,
    branch: str,
    *,
    commit_message: str,
    repo: str | None = None,
    auth_token: str | None = None,
    author_name: str = "gptme-resolver",
    author_email: str = "gptme-resolver@users.noreply.github.com",
    exclude: Sequence[str] = (),
) -> bool:
    """Commit pending changes onto ``branch`` and push to origin.

    Returns ``False`` when *exclude* removed every staged change, i.e. there
    was no agent work to preserve. The caller must then not claim an attempt
    branch and must not open a draft PR.
    """
    git(["checkout", "-B", branch], cwd=cwd)
    specs = _exclude_pathspecs(cwd, exclude)
    if specs:
        # Filtered add does not remove logs an agent already staged. Reset
        # only the excluded paths to HEAD, preserving their on-disk contents
        # and any previously tracked output without committing new artifacts.
        git(
            ["reset", "HEAD", "--", *_exclude_pathspecs(cwd, exclude, negative=False)],
            cwd=cwd,
        )
        git(["add", "-A", "--", ":/", *specs], cwd=cwd)
    else:
        git(["add", "-A"], cwd=cwd)
    staged = git(["diff", "--cached", "--name-only"], cwd=cwd)
    if not staged.strip():
        return False
    # Preserve even broken attempts: ambient quality hooks must not veto the
    # orchestrator's archival commit or push. Normal developer commits are unchanged.
    # Configure the attempt commit author explicitly; the workflow runs as the
    # default `actions` user otherwise.
    git(
        [
            "-c",
            f"user.name={author_name}",
            "-c",
            f"user.email={author_email}",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-m",
            commit_message,
        ],
        cwd=cwd,
    )
    push_branch(cwd, branch, repo=repo, auth_token=auth_token)
    return True


def push_existing_head(
    cwd: Path,
    branch: str,
    *,
    repo: str | None = None,
    auth_token: str | None = None,
) -> None:
    """Preserve the current HEAD on ``branch`` without creating a new commit."""
    git(["checkout", "-B", branch], cwd=cwd)
    push_branch(cwd, branch, repo=repo, auth_token=auth_token)


def _repo_default_branch(repo: str) -> str:
    """Return the default branch of *repo*, falling back to 'master'."""
    try:
        name = gh(
            [
                "repo",
                "view",
                "--repo",
                repo,
                "--json",
                "defaultBranchRef",
                "--jq",
                ".defaultBranchRef.name",
            ]
        ).strip()
        return name or "master"
    except subprocess.CalledProcessError:
        return "master"


def open_draft_pr(repo: str, issue_number: int, branch: str, summary: str) -> str:
    body = (
        f"{MARKER_COMMENT}\n\n"
        "Automated draft PR opened by the `gptme` resolver Action. This is a "
        "best-effort attempt — read the diff before merging.\n\n"
        f"Closes #{issue_number}\n\n"
        f"**Resolver summary:** {summary}\n"
    )
    base_branch = _repo_default_branch(repo)
    try:
        raw = gh(
            [
                "pr",
                "create",
                "--repo",
                repo,
                "--draft",
                "--base",
                base_branch,
                "--head",
                branch,
                "--title",
                f"[gptme-resolver] attempt for #{issue_number}",
                "--body",
                body,
            ]
        )
    except subprocess.CalledProcessError as e:
        # `gh pr create` fails for many reasons (auth, missing --base outside a
        # git workdir, GraphQL errors), not only because a PR already exists.
        # Probe explicitly for an open PR on this branch rather than
        # pattern-matching gh's (locale-dependent) stderr.
        existing = _existing_pr_url(repo, branch)
        if existing:
            return existing
        # No existing PR: surface the real create failure so the resolver
        # reports the actual reason instead of a confusing secondary error.
        if e.stderr:
            sys.stderr.write(f"gh pr create failed:\n{e.stderr}\n")
        raise
    return raw.strip().splitlines()[-1] if raw.strip() else ""


def _existing_pr_url(repo: str, branch: str) -> str | None:
    """Return the URL of an open PR for *branch*, or None if there is none.

    Used as an explicit probe after `gh pr create` fails, so a create failure
    is only treated as "PR already exists" when a PR genuinely does. Fails
    soft: any error while probing returns None so the caller can surface the
    original create failure instead of masking it.
    """
    try:
        raw = gh(
            [
                "pr",
                "list",
                "--repo",
                repo,
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "url",
                "-q",
                ".[0].url // empty",
            ]
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    return raw.strip() or None


def comment_on_issue(
    repo: str,
    issue_number: int,
    *,
    status: str,
    message: str,
    branch: str | None = None,
    pr_url: str | None = None,
) -> None:
    lines = [MARKER_COMMENT, ""]
    if status == "changes" and pr_url:
        lines.append(f"🛠️ gptme resolver opened a draft PR: {pr_url}\n\n{message}")
    elif status == "no_changes":
        lines.append(
            f"ℹ️ gptme resolver declined to make changes.\n\n**Reason:** {message}"
        )
        if branch:
            lines.append(f"\nPartial attempt preserved on branch `{branch}`.")
    else:
        lines.append(
            f"⚠️ gptme resolver failed to produce a usable result.\n\n"
            f"**Detail:** {message}"
        )
        if branch:
            lines.append(f"\nPartial attempt preserved on branch `{branch}`.")
    body = "\n".join(lines)
    post_issue_comment(repo, issue_number, body)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/repo")
    parser.add_argument("--issue", type=int, required=True, help="issue number")
    parser.add_argument(
        "--prompt-file",
        type=Path,
        default=Path(__file__).parent / "prompts" / "issue-resolver.md",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("output"),
        help="Directory for session log + status artifacts.",
    )
    parser.add_argument(
        "--workdir",
        type=Path,
        default=Path.cwd(),
        help="Repository working directory.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run gptme and print the proposed action without touching git or the issue.",
    )
    args = parser.parse_args(argv)

    issue = fetch_issue(args.repo, args.issue)
    template = args.prompt_file.read_text(encoding="utf-8")
    prompt = render_prompt(template, repo=args.repo, issue=issue)
    baseline_state = capture_repo_state(args.workdir)
    auth_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")

    gptme_output, gptme_stderr = run_gptme(
        prompt, model=os.environ.get("GPTME_MODEL"), workdir=args.workdir
    )
    write_output(args.output_dir, "gptme-stdout.log", gptme_output or "")
    write_output(args.output_dir, "gptme-stderr.log", gptme_stderr or "")

    status, message = parse_status(gptme_output)
    write_output(
        args.output_dir,
        "resolver-status.json",
        json.dumps({"status": status, "message": message}, indent=2),
    )

    branch = branch_for_issue(issue.number)
    pr_url: str | None = None
    # The output directory usually lives inside the target worktree. Exclude
    # it everywhere we judge or commit worktree state, so the resolver's own
    # logs are never mistaken for agent work.
    exclude_paths = [args.output_dir]
    worktree_dirty = has_git_changes(args.workdir, exclude=exclude_paths)
    repo_state_violation = detect_repo_state_violation(baseline_state, args.workdir)
    preserve_existing_head = (
        repo_state_violation is not None
        and capture_repo_state(args.workdir).head != baseline_state.head
    )

    if repo_state_violation is not None:
        status = "error"
        upstream_message = message
        message = repo_state_violation
        if upstream_message:
            message = f"{message} Upstream result: {upstream_message}"

    # gptme said "changes" — but only trust it if git actually sees changes AND
    # at least one write tool call succeeded.  If every patch/save errored, the
    # worktree is dirty for incidental reasons (e.g. a submodule bump) and
    # opening a draft PR would be bogus.
    if status == "changes" and worktree_dirty:
        tool_errors = extract_tool_errors(gptme_output or "")
        write_calls = count_write_tool_calls(gptme_output or "")
        error_count = count_tool_errors(gptme_output or "")
        if write_calls > 0 and error_count >= write_calls:
            # All write tool calls errored — reclassify and fall through to the
            # partial-work / error path below so the incidental changes are
            # pushed as a partial attempt, not as a false-positive success PR.
            status = "error"
            errors_block = "\n".join(f"- `{e}`" for e in tool_errors)
            message = (
                f"gptme reported changes but all {write_calls} write tool "
                f"call(s) errored. Tool execution errors:\n{errors_block}\n\n"
                f"Upstream summary: {message}"
            )
        else:
            if args.dry_run:
                print(f"[dry-run] Would push {branch} and open draft PR: {message}")
                return 0
            if not commit_and_push(
                args.workdir,
                branch,
                commit_message=f"gptme-resolver attempt for #{issue.number}\n\n{message}",
                repo=args.repo,
                auth_token=auth_token,
                exclude=exclude_paths,
            ):
                # Nothing outside the output directory changed; there is no
                # commit to turn into a draft PR.
                status = "error"
                message = (
                    "gptme reported changes but no files were modified. "
                    f"Upstream message: {message}"
                )
                comment_on_issue(
                    args.repo, issue.number, status=status, message=message
                )
                return 0
            pr_url = open_draft_pr(args.repo, issue.number, branch, message)
            comment_on_issue(
                args.repo,
                issue.number,
                status="changes",
                message=message,
                branch=branch,
                pr_url=pr_url,
            )
            print(f"Opened draft PR for #{issue.number} at {pr_url}")
            return 0

    # gptme said "changes" but worktree is clean — treat as a failed attempt.
    if status == "changes" and not worktree_dirty:
        status = "error"
        # Surface tool execution errors so the issue comment shows actionable
        # diagnostics without downloading the session artifact.  If no tool
        # errors are found, fall back to the generic description.
        tool_errors = extract_tool_errors(gptme_output or "")
        if tool_errors:
            errors_block = "\n".join(f"- `{e}`" for e in tool_errors)
            message = (
                "gptme reported changes but no files were modified. "
                f"Tool execution errors found in the session log:\n{errors_block}\n\n"
                f"Upstream summary: {message}"
            )
        else:
            message = (
                "gptme reported changes but no files were modified. "
                f"Upstream message: {message}"
            )

    # no_changes / error: preserve partial work if present, including an
    # unsolicited direct commit that moved HEAD but left the worktree clean.
    partial_branch: str | None = None
    if worktree_dirty or preserve_existing_head:
        if args.dry_run:
            action = (
                "push partial attempt" if worktree_dirty else "preserve mutated HEAD"
            )
            print(f"[dry-run] Would {action} on {branch}")
        else:
            if worktree_dirty:
                # Only claim a preserved attempt when something outside the
                # output directory was actually committed.
                if commit_and_push(
                    args.workdir,
                    branch,
                    commit_message=(
                        f"gptme-resolver partial attempt for #{issue.number}\n\n"
                        f"Status: {status}\n\n{message}"
                    ),
                    repo=args.repo,
                    auth_token=auth_token,
                    exclude=exclude_paths,
                ):
                    partial_branch = branch
            if partial_branch is None and preserve_existing_head:
                push_existing_head(
                    args.workdir,
                    branch,
                    repo=args.repo,
                    auth_token=auth_token,
                )
                partial_branch = branch

    if args.dry_run:
        print(f"[dry-run] Would comment on issue — status={status}, message={message}")
        return 0

    comment_on_issue(
        args.repo,
        issue.number,
        status=status,
        message=message,
        branch=partial_branch,
    )
    print(f"Resolver finished for #{issue.number}: status={status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
