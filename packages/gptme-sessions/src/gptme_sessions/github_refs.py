"""Extract GitHub PR/issue/branch references from normalized session transcripts.

Single extractor over :class:`~gptme_sessions.transcript.NormalizedMessage` so
all harnesses (Claude Code, Codex, gptme, Copilot, Grok, Pi, agy) share one
implementation.

Only assistant tool calls count, with their paired ``tool_result`` (matched
strictly by ``tool_call_id``) used to confirm success/failure or recover a
created PR/issue number. Tool outputs, ``--body``/heredoc/commit-message text
(apart from ``Closes #N``-style ``linked`` refs on created PRs/issues), and
user/system turns never produce refs.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from typing import Iterable

from .shell_parse import (
    _command_substitutions,
    _command_words,
    _gh_api_args,
    _gh_api_endpoint,
    _gh_api_parse,
    _gh_api_writes,
    _shell_c_script,
    _split_shell_segments,
    _strip_heredoc_bodies,
    command_repo_dir,
)
from .transcript import NormalizedMessage

# Actions ordered strongest-first.
ACTIONS: tuple[str, ...] = (
    "created",
    "merged",
    "pushed",
    "closed",
    "reopened",
    "reviewed",
    "commented",
    "edited",
    "checked_out",
    "linked",
    "ci",
    "viewed",
    "referenced",
)

ACTION_RANK: dict[str, int] = {action: idx for idx, action in enumerate(ACTIONS)}

# Actions that represent mutating/acting on a PR or issue (vs passive reading).
ACTED_ACTIONS: frozenset[str] = frozenset(
    {
        "created",
        "merged",
        "pushed",
        "closed",
        "reopened",
        "reviewed",
        "commented",
        "edited",
        "checked_out",
        "linked",
    }
)


def action_rank(action: str) -> int:
    """Return sort rank for an action (lower = stronger)."""
    return ACTION_RANK.get(action, len(ACTIONS))


@dataclass(frozen=True)
class ParsedRef:
    """Canonical GitHub reference parsed from text or URL."""

    repo: str  # lowercase owner/repo
    number: int
    kind: str  # "pr" | "issue" | "unknown"

    @property
    def canonical(self) -> str:
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class GitHubRefEvent:
    """One extracted GitHub reference event from an assistant tool call."""

    repo: str | None  # lowercase owner/repo; None = unresolved
    number: int | None  # None on branch-only pushed rows
    branch: str | None  # set on pushed rows (and created/checked_out when known)
    kind: str  # "pr" | "issue" | "unknown"
    action: str  # one of ACTIONS
    ok: int | None  # 1 confirmed, 0 failed, None unconfirmed
    seq: int  # turn index in normalized transcript
    ts: str | None = None


_OWNER_REPO_PAT = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"

_GH_URL_RE = re.compile(
    rf"https?://github\.com/({_OWNER_REPO_PAT})/(pull|pulls|issues)/(\d+)" r"(?:[/#?][^\s'\"<>]*)?",
    re.IGNORECASE,
)

_EXPLICIT_REF_RE = re.compile(
    rf"(?<![A-Za-z0-9_./-])({_OWNER_REPO_PAT})#(\d+)(?![0-9])",
)

_GH_API_REPO_NUM_RE = re.compile(
    rf"^(?:https?://api\.github\.com/)?/?repos/({_OWNER_REPO_PAT})/(pulls|issues)/(\d+)(?:/(.*))?$",
    re.IGNORECASE,
)

_LINKED_REF_RE = re.compile(
    rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+"
    rf"(?:(?:({_OWNER_REPO_PAT})#(\d+))|#(\d+)|"
    rf"https?://github\.com/({_OWNER_REPO_PAT})/(?:issues|pull)/(\d+))",
    re.IGNORECASE,
)

_REMOTE_URL_RE = re.compile(
    r"(?:https?://(?:[^/@\s]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
    rf"({_OWNER_REPO_PAT}?)(?:\.git)?/?$",
    re.IGNORECASE,
)

_SHELL_TOOL_NAMES = frozenset(
    {
        "bash",
        "shell",
        "exec_command",
        "run_command",
        "sh",
        "terminal",
        "run_shell_command",
    }
)

_FETCH_TOOL_NAMES = frozenset(
    {
        "webfetch",
        "web_fetch",
        "fetch",
        "read_url_content",
        "fetch_url",
    }
)

_FETCH_CLI_CMDS = frozenset({"curl", "wget", "http", "xh"})

# Flags on `gh pr/issue ...` that take a body/title/message value whose text
# must NOT be scanned for explicit refs.
_GH_TEXT_VALUE_FLAGS = frozenset(
    {
        "-b",
        "--body",
        "-t",
        "--title",
        "-m",
        "--message",
        "--subject",
        "-F",
        "--body-file",
    }
)

_GH_REPO_FLAGS = frozenset({"-R", "--repo"})

# Other value-taking flags on `gh pr/issue` subcommands so their values aren't
# mistaken for positional PR/issue numbers.
_GH_OTHER_VALUE_FLAGS = frozenset(
    {
        "-B",
        "--base",
        "-H",
        "--head",
        "-l",
        "--label",
        "--add-label",
        "--remove-label",
        "-a",
        "--assignee",
        "--add-assignee",
        "--remove-assignee",
        "-r",
        "--reviewer",
        "--add-reviewer",
        "--remove-reviewer",
        "-p",
        "--project",
        "-m",
        "--milestone",
        "-q",
        "--jq",
        "--json",
        "--template",
        "-c",
        "--comment",
        "--match-head-commit",
        "--author-email",
        "--branch",
        "-L",
        "--limit",
        "-s",
        "--state",
        "-S",
        "--search",
    }
)

_GIT_PUSH_VALUE_FLAGS = frozenset(
    {
        "--repo",
        "--receive-pack",
        "--exec",
        "--push-option",
        "-o",
        "--force-with-lease",
        "--signed",
    }
)

_GIT_PUSH_OUTPUT_BRANCH_RE = re.compile(
    r"(?:->|\[new branch\])\s+([A-Za-z0-9_./-]+)",
)

_GH_CHECKOUT_BRANCH_RE = re.compile(
    r"Switched to (?:a new )?branch '([^']+)'",
)


def parse_ref(text: str) -> ParsedRef | None:
    """Parse a GitHub PR/issue reference from CLI input or URL.

    Accepts ``owner/repo#N``, ``https://github.com/owner/repo/pull/N`` (with
    optional ``/files``, ``#issuecomment-...``, trailing slashes), and
    ``/issues/N`` URLs in any case. Returns ``None`` if not a valid ref.
    """
    s = text.strip()
    if not s:
        return None
    m = _GH_URL_RE.fullmatch(s)
    if m:
        repo = m.group(1).lower()
        seg = m.group(2).lower()
        kind = "pr" if seg in ("pull", "pulls") else "issue"
        return ParsedRef(repo=repo, number=int(m.group(3)), kind=kind)
    m = _EXPLICIT_REF_RE.fullmatch(s)
    if m:
        return ParsedRef(repo=m.group(1).lower(), number=int(m.group(2)), kind="unknown")
    return None


def _parse_github_remote_url(url: str) -> str | None:
    """Extract lowercase ``owner/repo`` from a GitHub git remote URL."""
    m = _REMOTE_URL_RE.match(url.strip())
    if not m:
        return None
    slug = m.group(1).rstrip("/")
    if slug.lower().endswith(".git"):
        slug = slug[:-4]
    if "/" not in slug:
        return None
    return slug.lower()


def resolve_repo_for_dir(
    directory: str | None,
    cache: dict[str, str | None] | None = None,
) -> str | None:
    """Resolve a local git directory to a lowercase GitHub ``owner/repo``.

    Prefers the remote marked ``gh-resolved = base`` (the way ``gh`` resolves
    forks). If no remote is marked ``base``, succeeds only when all GitHub
    remotes agree on a single ``owner/repo`` (or there is a single GitHub
    remote). Returns ``None`` when the directory is missing, not a git repo,
    or ambiguous — never guesses.
    """
    if not directory:
        return None
    norm = os.path.normpath(os.path.expanduser(directory))
    if cache is not None and norm in cache:
        return cache[norm]

    result: str | None = None
    if os.path.isdir(norm):
        try:
            proc = subprocess.run(
                ["git", "-C", norm, "config", "--get-regexp", r"^remote\..*\.(url|gh-resolved)$"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None

        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            urls: dict[str, str] = {}
            base_remotes: list[str] = []
            for line in proc.stdout.splitlines():
                key, _, value = line.partition(" ")
                if not value:
                    continue
                parts = key.split(".")
                if len(parts) < 3 or parts[0] != "remote":
                    continue
                remote_name = ".".join(parts[1:-1])
                field = parts[-1]
                if field == "url":
                    slug = _parse_github_remote_url(value)
                    if slug:
                        urls[remote_name] = slug
                elif field == "gh-resolved" and value.strip() == "base":
                    base_remotes.append(remote_name)

            # 1. Prefer remote explicitly marked gh-resolved=base.
            base_slugs = {urls[r] for r in base_remotes if r in urls}
            if len(base_slugs) == 1:
                result = next(iter(base_slugs))
            elif len(base_slugs) == 0:
                # 2. Otherwise succeed only if unambiguous.
                unique_slugs = set(urls.values())
                if len(unique_slugs) == 1:
                    result = next(iter(unique_slugs))

    if cache is not None:
        cache[norm] = result
    return result


def _is_shell_tool(msg: NormalizedMessage) -> bool:
    name = (msg.tool_name or "").lower()
    if name in _SHELL_TOOL_NAMES:
        return True
    if isinstance(msg.tool_input, dict) and any(
        k in msg.tool_input for k in ("command", "cmd", "CommandLine")
    ):
        return (
            name in ("", "shell", "bash") or "shell" in name or "bash" in name or "command" in name
        )
    return False


def _shell_command_text(msg: NormalizedMessage) -> str | None:
    inp = msg.tool_input
    if not isinstance(inp, dict):
        return None
    for key in ("command", "cmd", "CommandLine", "content", "raw"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def _extract_linked_refs(text: str, default_repo: str | None) -> list[tuple[str | None, int, str]]:
    """Extract ``Closes #N`` / ``Fixes owner/repo#N`` links from a body string."""
    found: list[tuple[str | None, int, str]] = []
    seen: set[tuple[str | None, int]] = set()
    for m in _LINKED_REF_RE.finditer(text):
        if m.group(1) and m.group(2):
            repo: str | None = m.group(1).lower()
            num = int(m.group(2))
        elif m.group(3):
            repo = default_repo
            num = int(m.group(3))
        elif m.group(4) and m.group(5):
            repo = m.group(4).lower()
            num = int(m.group(5))
        else:
            continue
        key = (repo, num)
        if key not in seen:
            seen.add(key)
            found.append((repo, num, "issue"))
    return found


def _extract_heredoc_bodies_for_cmd(cmd: str) -> str:
    """Return concatenated heredoc body text (for scanning ``linked`` refs on create)."""
    # Simple line-based heredoc collector for `<<EOF` / `<<'EOF'` / `<<-EOF`.
    bodies: list[str] = []
    lines = cmd.splitlines()
    i = 0
    heredoc_re = re.compile(r"<<(-?)\s*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([A-Za-z0-9_.-]+))")
    while i < len(lines):
        m = heredoc_re.search(lines[i])
        if m:
            strip_tabs = bool(m.group(1))
            delim = m.group(2) or m.group(3) or m.group(4)
            i += 1
            while i < len(lines):
                line = lines[i].lstrip("\t") if strip_tabs else lines[i]
                if line == delim:
                    break
                bodies.append(line)
                i += 1
        i += 1
    return "\n".join(bodies)


def _update_cwd_from_cd(segment: str, current_cwd: str | None) -> str | None:
    """Update tracked cwd when a segment is a ``cd <dir>`` command."""
    words = _command_words(segment)
    if not words or words[0] != "cd":
        return current_cwd
    if len(words) < 2:
        return current_cwd
    target = words[1]
    if target in ("-", "--"):
        return current_cwd
    target = os.path.expanduser(target)
    if os.path.isabs(target) or not current_cwd:
        return os.path.normpath(target)
    return os.path.normpath(os.path.join(current_cwd, target))


def _parse_gh_pr_or_issue(
    words: list[str],
    raw_cmd: str,
    cwd: str | None,
    repo_cache: dict[str, str | None],
    paired_result: NormalizedMessage | None,
    ok: int | None,
    seq: int,
    ts: str | None,
    last_pushed_branch: str | None,
) -> list[GitHubRefEvent]:
    """Parse a ``gh pr <subcmd>`` or ``gh issue <subcmd>`` invocation."""
    if len(words) < 3:
        return []
    noun = words[1]  # "pr" or "issue"
    sub = words[2]
    args = words[3:]

    # List/search commands never produce ref events (output-only negative).
    if sub in ("list", "status", "search"):
        return []

    explicit_repo: str | None = None
    body_texts: list[str] = []
    head_branch: str | None = None
    positionals: list[str] = []

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            positionals.extend(args[i + 1 :])
            break
        if tok in _GH_REPO_FLAGS and i + 1 < len(args):
            explicit_repo = args[i + 1].lower()
            i += 2
            continue
        if tok.startswith("--repo="):
            explicit_repo = tok.split("=", 1)[1].lower()
            i += 1
            continue
        if tok.startswith("-R") and len(tok) > 2:
            explicit_repo = tok[2:].lstrip("=").lower()
            i += 1
            continue
        if tok in ("-H", "--head") and i + 1 < len(args):
            head_branch = args[i + 1]
            i += 2
            continue
        if tok.startswith("--head="):
            head_branch = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in ("--branch",) and i + 1 < len(args):
            head_branch = args[i + 1]
            i += 2
            continue
        if tok in _GH_TEXT_VALUE_FLAGS:
            if i + 1 < len(args):
                if tok in ("-b", "--body"):
                    body_texts.append(args[i + 1])
                i += 2
            else:
                i += 1
            continue
        if any(tok.startswith(f"{f}=") for f in _GH_TEXT_VALUE_FLAGS if f.startswith("--")):
            flag, _, val = tok.partition("=")
            if flag == "--body":
                body_texts.append(val)
            i += 1
            continue
        if tok in _GH_OTHER_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        positionals.append(tok)
        i += 1

    # Helper to resolve repo when not given by URL or -R.
    def _resolve_repo() -> str | None:
        if explicit_repo:
            return explicit_repo
        return resolve_repo_for_dir(cwd, repo_cache)

    events: list[GitHubRefEvent] = []

    if sub == "create":
        # Recover created PR/issue number from paired tool_result URL.
        if paired_result is None:
            # No call_id / no paired result -> drop created without URL.
            return []
        result_text = paired_result.tool_result or paired_result.content or ""
        created_ref: ParsedRef | None = None
        for m in _GH_URL_RE.finditer(result_text):
            seg = m.group(2).lower()
            if (noun == "pr" and seg in ("pull", "pulls")) or (noun == "issue" and seg == "issues"):
                created_ref = ParsedRef(
                    repo=m.group(1).lower(),
                    number=int(m.group(3)),
                    kind=noun,
                )
                break
        if created_ref is None:
            return []
        branch = head_branch or (last_pushed_branch if noun == "pr" else None)
        events.append(
            GitHubRefEvent(
                repo=created_ref.repo,
                number=created_ref.number,
                branch=branch,
                kind=noun,
                action="created",
                ok=0 if paired_result.is_error else (1 if ok is None else ok),
                seq=seq,
                ts=ts,
            )
        )
        # Scan --body and heredoc bodies for `Closes #N` / `Fixes owner/repo#N`.
        combined_body = "\n".join(body_texts)
        heredoc_body = _extract_heredoc_bodies_for_cmd(raw_cmd)
        if heredoc_body:
            combined_body = f"{combined_body}\n{heredoc_body}" if combined_body else heredoc_body
        if combined_body:
            for l_repo, l_num, l_kind in _extract_linked_refs(combined_body, created_ref.repo):
                events.append(
                    GitHubRefEvent(
                        repo=l_repo,
                        number=l_num,
                        branch=None,
                        kind=l_kind,
                        action="linked",
                        ok=0 if paired_result.is_error else (1 if ok is None else ok),
                        seq=seq,
                        ts=ts,
                    )
                )
        return events

    sub_to_action: dict[str, str] = {
        "merge": "merged",
        "close": "closed",
        "reopen": "reopened",
        "review": "reviewed",
        "comment": "commented",
        "edit": "edited",
        "ready": "edited",
        "checkout": "checked_out",
        "checks": "ci",
        "view": "viewed",
        "diff": "viewed",
    }
    action = sub_to_action.get(sub)
    if action is None:
        return []

    target_repo: str | None = None
    target_num: int | None = None
    target_kind = noun

    if positionals:
        first = positionals[0]
        parsed = parse_ref(first)
        if parsed is not None:
            target_repo = parsed.repo
            target_num = parsed.number
            target_kind = parsed.kind if parsed.kind != "unknown" else noun
        elif first.lstrip("#").isdigit():
            target_num = int(first.lstrip("#"))
            target_repo = _resolve_repo()

    if target_num is None:
        return []

    out_branch: str | None = head_branch
    if action == "checked_out" and out_branch is None and paired_result is not None:
        cm = _GH_CHECKOUT_BRANCH_RE.search(paired_result.tool_result or paired_result.content or "")
        if cm:
            out_branch = cm.group(1)

    events.append(
        GitHubRefEvent(
            repo=target_repo,
            number=target_num,
            branch=out_branch,
            kind=target_kind,
            action=action,
            ok=ok,
            seq=seq,
            ts=ts,
        )
    )
    return events


def _parse_gh_api(
    segment: str,
    ok: int | None,
    seq: int,
    ts: str | None,
) -> list[GitHubRefEvent]:
    """Parse a ``gh api`` invocation targeting a PR or issue endpoint."""
    args = _gh_api_args(segment)
    if args is None:
        return []
    parsed = _gh_api_parse(args)
    if parsed.invalid:
        return []
    endpoint = _gh_api_endpoint(args)
    if not endpoint:
        return []
    m = _GH_API_REPO_NUM_RE.match(endpoint)
    if not m:
        return []
    repo = m.group(1).lower()
    kind = "pr" if m.group(2).lower() == "pulls" else "issue"
    number = int(m.group(3))
    suffix = (m.group(4) or "").lower().strip("/")

    writes = _gh_api_writes(args)
    if not writes:
        action = "ci" if suffix in ("checks", "statuses") else "viewed"
    else:
        if suffix.startswith("reviews"):
            action = "reviewed"
        elif suffix.startswith("comments"):
            action = "commented"
        elif suffix == "merge":
            action = "merged"
        else:
            # Check if state=closed or state=open was passed.
            action = "edited"
            for name, val in parsed.options:
                if name in ("--field", "--raw-field") and val:
                    if val == "state=closed":
                        action = "closed"
                    elif val == "state=open":
                        action = "reopened"

    return [
        GitHubRefEvent(
            repo=repo,
            number=number,
            branch=None,
            kind=kind,
            action=action,
            ok=ok,
            seq=seq,
            ts=ts,
        )
    ]


def _parse_git_push(
    words: list[str],
    segment: str,
    cwd: str | None,
    repo_cache: dict[str, str | None],
    paired_result: NormalizedMessage | None,
    ok: int | None,
    seq: int,
    ts: str | None,
) -> list[GitHubRefEvent]:
    """Parse a ``git push`` invocation into a branch ``pushed`` event."""
    # Find 'push' subcommand index (skipping git global options like -C <dir>).
    push_idx = -1
    i = 1
    while i < len(words):
        w = words[i]
        if w in ("-C", "-c", "--git-dir", "--work-tree"):
            i += 2
            continue
        if w.startswith("-"):
            i += 1
            continue
        if w == "push":
            push_idx = i
        break
    if push_idx < 0:
        return []

    push_args = words[push_idx + 1 :]
    if any(w in ("-n", "--dry-run") for w in push_args):
        return []

    # Collect positional args (remote, refspecs).
    positionals: list[str] = []
    i = 0
    while i < len(push_args):
        w = push_args[i]
        if w == "--":
            positionals.extend(push_args[i + 1 :])
            break
        if w in _GIT_PUSH_VALUE_FLAGS:
            i += 2
            continue
        if w.startswith("-"):
            i += 1
            continue
        positionals.append(w)
        i += 1

    branch: str | None = None
    if len(positionals) >= 2:
        refspec = positionals[1].lstrip("+")
        if ":" in refspec:
            dst = refspec.split(":", 1)[1]
            branch = dst.removeprefix("refs/heads/") if dst else None
        else:
            branch = refspec.removeprefix("refs/heads/")
    elif paired_result is not None:
        m = _GIT_PUSH_OUTPUT_BRANCH_RE.search(
            paired_result.tool_result or paired_result.content or ""
        )
        if m:
            branch = m.group(1)

    if not branch or branch in ("HEAD",):
        return []

    # Resolve directory via command_repo_dir (handles git -C).
    repo_dir = command_repo_dir(segment, cwd=cwd)
    repo = resolve_repo_for_dir(repo_dir, repo_cache)
    return [
        GitHubRefEvent(
            repo=repo,
            number=None,
            branch=branch,
            kind="pr",
            action="pushed",
            ok=ok,
            seq=seq,
            ts=ts,
        )
    ]


def _parse_explicit_cli_refs(
    words: list[str],
    ok: int | None,
    seq: int,
    ts: str | None,
) -> list[GitHubRefEvent]:
    """Extract explicit ``owner/repo#N`` or GitHub URLs from non-gh CLI args."""
    if not words:
        return []
    prog = words[0].rsplit("/", 1)[-1]
    action = "viewed" if prog in _FETCH_CLI_CMDS else "referenced"

    events: list[GitHubRefEvent] = []
    seen: set[tuple[str, int]] = set()
    skip_next = False
    for tok in words[1:]:
        if skip_next:
            skip_next = False
            continue
        if tok in ("-m", "--message", "-b", "--body", "-t", "--title", "-d", "--data"):
            skip_next = True
            continue
        if tok.startswith(("--message=", "--body=", "--title=", "--data=")):
            continue
        # Check full token as ref or URL first, then scan inside token (e.g. --pr=owner/repo#12).
        for m in _GH_URL_RE.finditer(tok):
            repo = m.group(1).lower()
            seg = m.group(2).lower()
            kind = "pr" if seg in ("pull", "pulls") else "issue"
            num = int(m.group(3))
            if (repo, num) not in seen:
                seen.add((repo, num))
                events.append(
                    GitHubRefEvent(
                        repo=repo,
                        number=num,
                        branch=None,
                        kind=kind,
                        action=action,
                        ok=ok,
                        seq=seq,
                        ts=ts,
                    )
                )
        for m in _EXPLICIT_REF_RE.finditer(tok):
            repo = m.group(1).lower()
            num = int(m.group(2))
            if (repo, num) not in seen:
                seen.add((repo, num))
                events.append(
                    GitHubRefEvent(
                        repo=repo,
                        number=num,
                        branch=None,
                        kind="unknown",
                        action=action,
                        ok=ok,
                        seq=seq,
                        ts=ts,
                    )
                )
    return events


def _extract_from_shell_command(
    raw_cmd: str,
    cwd: str | None,
    repo_cache: dict[str, str | None],
    paired_result: NormalizedMessage | None,
    seq: int,
    ts: str | None,
    last_pushed_branch: str | None,
) -> tuple[list[GitHubRefEvent], str | None]:
    """Extract GitHub ref events from one shell tool call."""
    stripped = _strip_heredoc_bodies(raw_cmd)
    segments = [s for s in _split_shell_segments(stripped) if s.strip()]

    # Multi-command shell calls only have one final exit code; retain ok=None
    # for individual actions rather than attributing a blanket pass/fail.
    if paired_result is None or len(segments) > 1:
        seg_ok: int | None = None
    else:
        seg_ok = 0 if paired_result.is_error else 1

    events: list[GitHubRefEvent] = []
    cur_cwd = cwd
    pushed_branch = last_pushed_branch

    def _process_segments(segs: list[str], ok_val: int | None) -> None:
        nonlocal cur_cwd, pushed_branch
        for seg in segs:
            script = _shell_c_script(seg)
            if script is not None:
                inner = [
                    s for s in _split_shell_segments(_strip_heredoc_bodies(script)) if s.strip()
                ]
                _process_segments(inner, None if len(inner) > 1 else ok_val)
                continue

            cur_cwd = _update_cwd_from_cd(seg, cur_cwd)
            words = _command_words(seg)
            if not words:
                continue
            prog = words[0].rsplit("/", 1)[-1]

            if prog == "gh" and len(words) >= 2:
                sub_group = words[1]
                if sub_group in ("pr", "issue"):
                    events.extend(
                        _parse_gh_pr_or_issue(
                            words,
                            raw_cmd,
                            cur_cwd,
                            repo_cache,
                            paired_result,
                            ok_val,
                            seq,
                            ts,
                            pushed_branch,
                        )
                    )
                    continue
                if sub_group == "api":
                    events.extend(_parse_gh_api(seg, ok_val, seq, ts))
                    continue
                # Other `gh` subcommands (e.g. `gh search`, `gh repo view`): skip.
                continue

            if prog == "git":
                push_events = _parse_git_push(
                    words,
                    seg,
                    cur_cwd,
                    repo_cache,
                    paired_result,
                    ok_val,
                    seq,
                    ts,
                )
                if push_events:
                    events.extend(push_events)
                    if push_events[-1].branch:
                        pushed_branch = push_events[-1].branch
                    continue
                # Skip git commit/log/etc. so commit messages aren't treated as referenced.
                continue

            events.extend(_parse_explicit_cli_refs(words, ok_val, seq, ts))

    _process_segments(segments, seg_ok)

    # Also inspect executable command substitutions (`$(...)`).
    for sub in _command_substitutions(stripped):
        sub_segs = [s for s in _split_shell_segments(sub) if s.strip()]
        _process_segments(sub_segs, None)

    return events, pushed_branch


def _extract_from_non_shell_tool(
    msg: NormalizedMessage,
    paired_result: NormalizedMessage | None,
    seq: int,
    ts: str | None,
) -> list[GitHubRefEvent]:
    """Extract GitHub ref events from MCP GitHub tools or web-fetch tools."""
    name = (msg.tool_name or "").lower()
    inp = msg.tool_input if isinstance(msg.tool_input, dict) else {}
    ok: int | None = None if paired_result is None else (0 if paired_result.is_error else 1)

    # Web fetch tools fetching a GitHub PR/issue URL.
    if name in _FETCH_TOOL_NAMES or "fetch" in name:
        url = inp.get("url") or inp.get("Url") or ""
        if isinstance(url, str):
            parsed = parse_ref(url)
            if parsed is not None:
                return [
                    GitHubRefEvent(
                        repo=parsed.repo,
                        number=parsed.number,
                        branch=None,
                        kind=parsed.kind,
                        action="viewed",
                        ok=ok,
                        seq=seq,
                        ts=ts,
                    )
                ]

    # GitHub MCP get/view tools.
    if "github" in name and any(k in name for k in ("get", "view", "read")):
        owner = inp.get("owner")
        repo_name = inp.get("repo")
        num = inp.get("pull_number") or inp.get("issue_number") or inp.get("number")
        if isinstance(owner, str) and isinstance(repo_name, str) and isinstance(num, int):
            kind = "pr" if "pull" in name or "pull_number" in inp else "issue"
            return [
                GitHubRefEvent(
                    repo=f"{owner}/{repo_name}".lower(),
                    number=num,
                    branch=None,
                    kind=kind,
                    action="viewed",
                    ok=ok,
                    seq=seq,
                    ts=ts,
                )
            ]

    return []


def extract_github_refs(
    messages: Iterable[NormalizedMessage],
    *,
    project: str | None = None,
    repo_cache: dict[str, str | None] | None = None,
) -> list[GitHubRefEvent]:
    """Extract all GitHub PR/issue/branch ref events from normalized turns.

    Parameters
    ----------
    messages : Iterable[NormalizedMessage]
        Normalized turns of a single session, in order (``seq`` is the 0-based
        index into this sequence).
    project : str | None
        Fallback working directory when a turn does not carry ``msg.cwd``.
    repo_cache : dict[str, str | None] | None
        Optional directory -> ``owner/repo`` cache shared across sessions
        during indexing.
    """
    msg_list = list(messages)
    cache = repo_cache if repo_cache is not None else {}

    # Index tool_result turns strictly by tool_call_id.
    results_by_id: dict[str, NormalizedMessage] = {}
    for m in msg_list:
        if m.role == "tool_result" and m.tool_call_id:
            results_by_id[m.tool_call_id] = m

    events: list[GitHubRefEvent] = []
    last_pushed_branch: str | None = None

    for seq, msg in enumerate(msg_list):
        if msg.role != "assistant" or not msg.tool_name:
            continue

        paired = results_by_id.get(msg.tool_call_id) if msg.tool_call_id else None
        turn_cwd = msg.cwd or project

        if _is_shell_tool(msg):
            cmd = _shell_command_text(msg)
            if not cmd:
                continue
            call_events, last_pushed_branch = _extract_from_shell_command(
                cmd,
                turn_cwd,
                cache,
                paired,
                seq,
                msg.timestamp,
                last_pushed_branch,
            )
            events.extend(call_events)
        else:
            events.extend(_extract_from_non_shell_tool(msg, paired, seq, msg.timestamp))

    return events
