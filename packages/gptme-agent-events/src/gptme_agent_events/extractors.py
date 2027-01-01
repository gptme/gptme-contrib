"""Per-harness extractors: one trajectory record in, zero or more events out.

Each extractor is stateful per trajectory file. It remembers tool calls that
are still waiting for a result, so a commit, push or PR is only reported once
its tool result shows it succeeded, and a failed call becomes an ``error``.

Only metadata is read: tool names, call ids, stop reasons, exit status. Shell
commands are inspected in memory to classify them (test run, commit, push) but
are never copied into an event.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from functools import lru_cache, partial
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from gptme_sessions.codex_results import CodexResult, decode_codex_result
from gptme_sessions.shell_dirs import command_repo_dir
from gptme_sessions.shell_parse import (
    git_push_destination,
    git_push_refspecs,
    has_pr_create_command,
)
from gptme_sessions.transcript import parse_gptme_toolcalls
from gptme_sessions.transcript_source import gptme_parts

from .classify import classify_tool, landing_kinds
from .event import AgentEvent, normalize_ts
from .remote import github_remote_slug

_COMMIT_LINE_RE = re.compile(r"^\[[^\]\n]*?\b([0-9a-f]{7,40})\]", re.MULTILINE)
# `git push` reports each updated ref as `old..new` (or `old...new` when forced).
_PUSH_RANGE_RE = re.compile(r"^\s*\+?\s*[0-9a-f]{7,40}\.\.\.?([0-9a-f]{7,40})\s", re.MULTILINE)
_PR_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/\d+")
# `gh pr create` for a branch that has a PR: it opens nothing, and prints that PR's URL.
_PR_EXISTS_RE = re.compile(r"^a pull request for branch .* already exists:", re.MULTILINE)


def github_slug(directory: str) -> str | None:
    """``owner/name`` of a local checkout's origin; cache successes only."""
    try:
        return _github_slug(directory)
    except LookupError:
        return None


@lru_cache(maxsize=2048)
def _github_slug(directory: str) -> str:
    # lru_cache does not cache exceptions, allowing failed lookups to recover.
    if not os.path.isabs(directory) or not os.path.isdir(directory):
        raise LookupError(directory)
    try:
        url = subprocess.run(
            ["git", "-C", directory, "remote", "get-url", "origin"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise LookupError(directory) from exc
    slug = github_remote_slug(url)
    if not slug:
        raise LookupError(directory)
    return slug


# Preserve the cache invalidation hook used by callers and tests.
github_slug.cache_clear = _github_slug.cache_clear  # type: ignore[attr-defined]


def landing_detail(kind: str, command: str | None, cwd: str | None, output: str) -> dict:
    """Public-linkable facts about a landed commit/push/PR: repo slug, sha, url."""
    detail: dict[str, str] = {}
    if kind == "pr_open":
        # Even a single URL may come from an earlier lookup rather than the
        # create. Link only output that can be attributed to creation.
        m = _PR_URL_RE.search(output)
        if m and has_pr_create_command(command or ""):
            detail = {"repo": m.group(1), "url": m.group(0)}
        return detail
    directory = command_repo_dir(command or "", cwd)
    if directory:
        detail["dir"] = directory  # private: where the commit/push ran
    # Only git's remote-tracking reflog identifies a push destination reliably.
    # Shell-only pushes remain unlinked rather than assuming origin.
    slug = github_slug(directory) if directory and kind == "commit" else None
    if slug:
        detail["repo"] = slug
    if kind == "commit":
        m = _COMMIT_LINE_RE.search(output)
        if m:
            detail["sha"] = m.group(1)
    elif kind == "push":
        # Read only status lines in a `To ...` push section, never ranges from
        # `git fetch && git push`. Require exactly one ref update, including
        # new/deleted refs in the count: one shell event cannot identify a
        # multi-ref push even when all ranges name the same tip.
        updates = []
        destination = ""
        in_push = False
        for line in output.splitlines():
            if line.startswith("To "):
                destination = line[3:].strip()
                in_push = True
            elif in_push and line.startswith(" ") and (" -> " in line or "[deleted]" in line):
                updates.append((destination, line))
            elif line.startswith("From "):
                in_push = False
        if len(updates) == 1:
            destination, status = updates[0]
            match = _PUSH_RANGE_RE.match(status)
            if match:
                detail["sha"] = match.group(1)
            # Keep only a remote-tracking ref, never a URL (possibly carrying
            # credentials). An unconfigured URL gets "": it leaves no reflog to
            # pair with. A destination several remotes share gets no ref, so the
            # follower pairs it by proximity as before instead of never; its
            # candidate refs still let a reflog that arrives late consume it.
            if directory and " -> " in status:
                branch = status.split(" -> ", 1)[1].split()[0]
                refs = _push_refs(directory, destination, branch)
                if refs is not None and len(refs) <= 1:
                    detail["ref"] = refs[0] if refs else ""
                elif refs is not None:
                    # Space-separated: git ref names cannot contain spaces.
                    detail["refs"] = " ".join(refs)
        elif not updates and directory:
            # `git push -q` prints no section; the command still says where to.
            remote = _push_remote(directory, git_push_destination(command or ""))
            if remote and not _updates_branches_only(directory, command or ""):
                remote = None  # tags and deletions leave no reflog entry to pair with
            if remote:
                refs = _quiet_push_refs(directory, remote, git_push_refspecs(command or ""))
                if refs is None:
                    detail["remote"] = remote  # branch unknown: pair by remote
                elif len(refs) == 1:
                    detail["ref"] = refs[0]
                elif refs:
                    detail["refs"] = " ".join(refs)
                else:
                    detail["ref"] = ""  # no tracking ref moves, so no reflog to pair with
            elif remote is not None:
                moved = _refs_moved_by_url_push(directory, command or "")
                detail["refs" if len(moved) > 1 else "ref"] = " ".join(moved)
    return detail


def _push_refs(directory: str, destination: str, branch: str) -> list[str] | None:
    """Map git's printed destination to the configured push remotes' refs.

    Empty when no remote pushes there; several when remotes share the URL;
    None when git failed, so nothing is known.
    """
    # check=True: a git that exits non-zero (e.g. dubious ownership) printed
    # no remotes, which says nothing about whether one pushes there.
    try:
        remotes = subprocess.run(
            ["git", "-C", directory, "remote"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.splitlines()
        matches = []
        for remote in remotes:
            urls = subprocess.run(
                ["git", "-C", directory, "remote", "get-url", "--push", "--all", remote],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            ).stdout.splitlines()
            if any(_without_userinfo(url) == destination for url in urls):
                matches.append(remote)
        return sorted(f"{remote}/{branch}" for remote in matches)
    except (OSError, subprocess.SubprocessError):
        return None


def _updates_branches_only(directory: str, command: str) -> bool:
    """Whether the quiet push can only have moved ``refs/remotes`` branches."""
    specs = git_push_refspecs(command)
    if specs is None:
        return False

    def exists(ref: str) -> bool:
        run = subprocess.run(
            ["git", "-C", directory, "rev-parse", "-q", "--verify", ref],
            capture_output=True,
            timeout=5,
        )
        return run.returncode == 0

    try:
        for spec in specs:
            src = spec.lstrip("+").split(":", 1)[0]
            if exists(f"refs/tags/{src}") and not exists(f"refs/heads/{src}"):
                return False  # a tag push writes no refs/remotes reflog entry
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _quiet_push_refs(directory: str, remote: str, specs: list[str] | None) -> list[str] | None:
    """The remote-tracking refs a quiet push to ``remote`` moves.

    Only a ref that the remote's fetch refspec maps gets updated (and logged):
    a single-branch clone tracks one branch, so pushing another leaves no
    receipt and the result is empty. None when the branches cannot be told.
    """
    git = ["git", "-C", directory]
    run = partial(subprocess.run, capture_output=True, text=True, timeout=5)
    try:
        configured = run([*git, "config", "--get-all", f"remote.{remote}.push"])
        if configured.returncode not in (0, 1):
            return None
        if not specs:
            specs = configured.stdout.splitlines()
            if not specs:
                # @{push} needs an existing tracking ref. Configuration describes
                # the destination even on a first push or a single-branch clone.
                current = run([*git, "symbolic-ref", "-q", "HEAD"])
                name = current.stdout.strip().removeprefix("refs/heads/")
                mode = _push_config(directory, "push.default") or "simple"
                if (
                    current.returncode
                    or not name
                    or mode not in ("current", "simple", "upstream", "tracking")
                ):
                    return None
                upstream_remote = _push_config(directory, f"branch.{name}.remote")
                destination = name
                if mode in ("upstream", "tracking") or (
                    mode == "simple" and upstream_remote == remote
                ):
                    destination = _push_config(directory, f"branch.{name}.merge")
                    if not destination:
                        return None
                specs = [f"{name}:{destination}"]
        branches = []
        for spec in specs:
            src, _, dst = spec.lstrip("+").partition(":")
            branch = (dst or src).removeprefix("refs/heads/")
            if src == "HEAD" and not dst:
                head = run([*git, "symbolic-ref", "-q", "HEAD"])
                branch = (
                    head.stdout.strip().removeprefix("refs/heads/") if head.returncode == 0 else ""
                )
            elif not dst:
                # Git also accepts abbreviated sources such as heads/main;
                # their destination is the resolved branch, not that spelling.
                source = run([*git, "rev-parse", "--symbolic-full-name", "--verify", src])
                full = source.stdout.strip()
                if source.returncode == 0 and full.startswith("refs/heads/"):
                    destination = _refspec_destination(configured.stdout.splitlines(), full) or full
                    branch = destination.removeprefix("refs/heads/")
            if not branch or branch.startswith("refs/") or "*" in branch:
                return None
            branches.append(branch)
        # Exit 1 is "no such key": a remote without fetch refspecs tracks nothing.
        fetch = run([*git, "config", "--get-all", f"remote.{remote}.fetch"])
        if fetch.returncode not in (0, 1):
            return None
        refs = {
            ref
            for branch in branches
            if (ref := _tracking_ref(fetch.stdout.splitlines(), f"refs/heads/{branch}"))
        }
        return sorted(refs)
    except (OSError, subprocess.SubprocessError):
        return None


def _refs_moved_by_url_push(directory: str, command: str) -> list[str]:
    """The tracking refs a quiet push to a URL moved.

    Git 2.43 moves none, even for the URL of a configured remote; 2.56 does. So
    look: the ref's last reflog entry is a push, and it is at what was pushed.
    """
    url, specs = git_push_destination(command), git_push_refspecs(command)
    if not url or not specs or len(specs) != 1 or not _updates_branches_only(directory, command):
        return []
    source = specs[0].lstrip("+").split(":", 1)[0]
    run = partial(subprocess.run, capture_output=True, text=True, timeout=5, check=True)
    git = ["git", "-C", directory]
    moved = []
    try:
        tip = run([*git, "rev-parse", "--verify", f"{source}^{{commit}}"]).stdout.strip()
        for remote in run([*git, "remote"]).stdout.split():
            urls = run([*git, "remote", "get-url", "--push", "--all", remote]).stdout.splitlines()
            if url not in urls:
                continue
            for ref in _quiet_push_refs(directory, remote, specs) or []:
                last = run(
                    [*git, "log", "-g", "-1", "--format=%H %gs", f"refs/remotes/{ref}"], check=False
                )
                if last.stdout.strip() == f"{tip} update by push":
                    moved.append(ref)
    except (OSError, subprocess.SubprocessError):
        return []
    return moved


def _tracking_ref(fetch_specs: list[str], head: str) -> str | None:
    """Where the first fetch refspec matching ``head`` stores it, under refs/remotes/."""
    dst = _refspec_destination(fetch_specs, head)
    return dst.removeprefix("refs/remotes/") if dst and dst.startswith("refs/remotes/") else None


def _refspec_destination(specs: list[str], head: str) -> str | None:
    """The first exact or wildcard refspec destination matching a full ref."""
    for spec in specs:
        src, _, dst = spec.lstrip("+").partition(":")
        if not dst:
            continue
        before, star, after = src.partition("*")
        if star:
            if not (head.startswith(before) and head.endswith(after)):
                continue
            if len(head) < len(before) + len(after):
                continue
            dst = dst.replace("*", head[len(before) : len(head) - len(after)], 1)
        elif src != head:
            continue
        return dst
    return None


def _push_config(directory: str, key: str) -> str:
    result = subprocess.run(
        ["git", "-C", directory, "config", "--get", key],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.stdout.strip()


def _push_remote(directory: str, destination: str | None) -> str | None:
    """The configured remote a push named ("" for git's default) went to.

    Empty when it is a URL or path; None when unknown.
    """
    if destination is None:
        return None
    git = ["git", "-C", directory]
    try:
        run = partial(subprocess.run, capture_output=True, text=True, timeout=5, check=True)
        remotes = run([*git, "remote"]).stdout.split()
        if destination in remotes:
            return destination
        if not destination:
            # Preserve the unknown destination for an unborn checkout.
            run([*git, "rev-parse", "--verify", "HEAD"])
            branch = (
                run([*git, "symbolic-ref", "-q", "HEAD"], check=False)
                .stdout.strip()
                .removeprefix("refs/heads/")
            )
            target = (
                _push_config(directory, f"branch.{branch}.pushRemote")
                or _push_config(directory, "remote.pushDefault")
                or _push_config(directory, f"branch.{branch}.remote")
                or (remotes[0] if len(remotes) == 1 else "origin")
            )
            return target if target in remotes else None
    except (OSError, subprocess.SubprocessError):
        return None
    return ""  # a URL or path: see _refs_moved_by_url_push


def _without_userinfo(url: str) -> str:
    if "://" not in url:
        host, separator, path = url.partition(":")
        if separator and "/" not in host:
            return f"{host.rsplit('@', 1)[-1]}:{path}"
        return url
    try:
        parsed = urlsplit(url)
    except ValueError:
        # Git accepts malformed unused remote URLs; they cannot identify a push.
        return ""
    return urlunsplit(parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]))


def result_text(content: Any) -> str:
    """Flatten a tool result (string, or list of text blocks) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


class Extractor:
    harness = ""

    def __init__(self, session: str, agent: str = "", subagent: bool = False) -> None:
        self.session = session
        self.agent = agent
        self.subagent = subagent
        self.cwd: str | None = None
        # call id -> (tool name, kinds to emit on success, command, cwd)
        self._pending: dict[str, tuple[str, list[str], str | None, str | None]] = {}

    @property
    def has_open_calls(self) -> bool:
        """Whether a tool call was seen whose result has not arrived yet."""
        return bool(self._pending)

    def feed(self, rec: dict[str, Any]) -> list[AgentEvent]:
        raise NotImplementedError

    def _ev(self, kind: str, ts: Any, **kw: Any) -> AgentEvent:
        kw.setdefault("subagent", self.subagent)
        if self.cwd:
            # Where the agent is working: private cwd, plus the repo it belongs to.
            context: dict[str, str] = {"cwd": self.cwd}
            slug = github_slug(self.cwd)
            if slug and kind not in ("commit", "push", "pr_open"):
                context["repo"] = slug
            kw["detail"] = {**context, **(kw.get("detail") or {})}
        return AgentEvent(
            kind=kind,
            ts=normalize_ts(ts),
            harness=self.harness,
            session=self.session,
            agent=self.agent,
            **kw,
        )

    def _tool(self, ts: Any, name: str, command: str | None, call_id: str | None, **kw: Any):
        """Emit a tool event and remember what its success would mean."""
        cls = classify_tool(self.harness, name, command)
        kinds = landing_kinds(command) if cls in ("shell", "test") else []
        if call_id:
            self._pending[call_id] = (name, kinds, command if kinds else None, self.cwd)
        return self._ev("tool", ts, tool=name, tool_class=cls, **kw), kinds

    def _landed(
        self,
        ts: Any,
        name: str,
        kinds: list[str],
        command: str | None,
        cwd: str | None,
        output: str,
        **kw: Any,
    ) -> list[AgentEvent]:
        return [
            self._ev(k, ts, tool=name, detail=landing_detail(k, command, cwd, output), **kw)
            for k in kinds
            if not (k == "pr_open" and _PR_EXISTS_RE.search(output))
        ]

    def _result(
        self, ts: Any, call_id: str, failed: bool, output: str = "", **kw: Any
    ) -> list[AgentEvent]:
        if call_id not in self._pending:
            return []
        name, kinds, command, cwd = self._pending.pop(call_id)
        if failed:
            return [self._ev("error", ts, tool=name, **kw)]
        return self._landed(ts, name, kinds, command, cwd, output, **kw)


# What Claude Code returns for a command it leaves running: started in the
# background, or moved there by a timeout or an incoming message.
_CLAUDE_BACKGROUND_RE = re.compile(r"Command [^\n]{0,90}\bbackground (?:with |\()ID: \w")


class ClaudeCodeExtractor(Extractor):
    """Claude Code transcripts: ``~/.claude/projects/<slug>/<session>.jsonl``."""

    harness = "claude-code"

    def __init__(self, session: str, agent: str = "", subagent: bool = False) -> None:
        super().__init__(session, agent, subagent)
        # One assistant message is written as several rows (one per content
        # block) that all carry its stop_reason; report the turn end once.
        self._last_ended: str | None = None

    def feed(self, rec: dict[str, Any]) -> list[AgentEvent]:
        rtype = rec.get("type")
        if rtype not in ("assistant", "user"):
            return []
        sid = rec.get("sessionId")
        if isinstance(sid, str) and sid:
            self.session = sid
        ts = rec.get("timestamp")
        if isinstance(rec.get("cwd"), str):
            self.cwd = rec["cwd"]
        sub = {"subagent": True} if rec.get("isSidechain") else {}
        msg = rec.get("message")
        if not isinstance(msg, dict):
            return []
        content = msg.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        out: list[AgentEvent] = []

        if rtype == "assistant":
            for block in blocks:
                if block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or "")
                inp = block.get("input")
                inp = inp if isinstance(inp, dict) else {}
                command = inp.get("command") if name == "Bash" else None
                path = inp.get("file_path") or inp.get("notebook_path")
                detail = {"path": path} if isinstance(path, str) else {}
                ev, _ = self._tool(
                    ts,
                    name,
                    command if isinstance(command, str) else None,
                    block.get("id") if isinstance(block.get("id"), str) else None,
                    detail=detail,
                    **sub,
                )
                if ev.tool_class != "write":
                    ev.detail.pop("path", None)  # paths only for writes
                out.append(ev)
            if msg.get("stop_reason") == "end_turn":
                mid = msg.get("id")
                if not (isinstance(mid, str) and mid == self._last_ended):
                    self._last_ended = mid if isinstance(mid, str) else None
                    out.append(self._ev("turn_end", ts, **sub))
        else:
            for block in blocks:
                if block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                    text = result_text(block.get("content"))
                    if _CLAUDE_BACKGROUND_RE.match(text):
                        self._pending.pop(block["tool_use_id"], None)
                        continue  # still running: nothing has landed or failed yet
                    out += self._result(
                        ts,
                        block["tool_use_id"],
                        bool(block.get("is_error")),
                        text,
                        **sub,
                    )
        return out


# gptme's own result framing, outside the fenced stdout/stderr blocks: a tool
# exception ("Error executing tool ...") or a shell status line. Matching only
# there keeps a line like "error: ..." printed by a hook during a successful
# commit from turning the commit into an error.
_GPTME_FENCED_RE = re.compile(r"^```.*?^```[ \t]*$", re.MULTILINE | re.DOTALL)
# A command stopped by the timeout or the output cap has no return code line.
_GPTME_STATUS_RE = re.compile(
    r"^(?:Return code: -?[1-9]\d*|Process interrupted\b"
    r"|Command timed out \(after |Command killed \(output exceeded )",
    re.MULTILINE,
)
_GPTME_BACKGROUND_RE = re.compile(r"(?:Promoted to|Started) background shell job #\d+")


def gptme_result_failed(content: str) -> bool:
    if content.lstrip().startswith("Error"):
        return True
    return bool(_GPTME_STATUS_RE.search(_GPTME_FENCED_RE.sub("", content)))


class GptmeExtractor(Extractor):
    """gptme conversation logs: ``<logs>/<conversation>/conversation.jsonl``."""

    harness = "gptme"

    def feed(self, rec: dict[str, Any]) -> list[AgentEvent]:
        role = rec.get("role")
        ts = rec.get("timestamp")
        content = rec.get("content")
        content = content if isinstance(content, str) else ""
        if role == "system":
            call_id = rec.get("call_id")
            if isinstance(call_id, str):
                if _GPTME_BACKGROUND_RE.match(content):
                    self._pending.pop(call_id, None)
                    return []  # still running: nothing has landed or failed yet
                failed = gptme_result_failed(content)
                return self._result(ts, call_id, failed, content)
            return []
        if role != "assistant":
            return []

        out: list[AgentEvent] = []
        # A tool example drafted inside thinking is not a call (as in the transcript reader).
        calls = self._tool_calls(gptme_parts(rec)[0] if isinstance(rec.get("content"), str) else "")
        for name, call_id, command, path in calls:
            ev, kinds = self._tool(ts, name, command, call_id)
            if ev.tool_class == "write" and path:
                ev.detail["path"] = path
            out.append(ev)
            if call_id is None:
                # Markdown and XML results carry no call id to pair with, so
                # report landings when the call is made.
                out += self._landed(ts, name, kinds, command, self.cwd, "")
        # `complete` is how an autonomous session says it is done.
        if not calls or any(name == "complete" for name, *_ in calls):
            out.append(self._ev("turn_end", ts))
        return out

    @staticmethod
    def _tool_calls(content: str) -> list[tuple[str, str | None, str | None, str | None]]:
        """``(tool, call id, shell command, path)`` of each call in a message."""
        calls = []
        for call in parse_gptme_toolcalls(content):
            name, args = call["tool_name"], call["tool_input"]
            command = args.get("command")
            if command is None and name in ("shell", "gh", "tmux"):
                command = args.get("content")
            command = command if isinstance(command, str) else None
            if name == "gh" and command:
                command = "gh " + command
            path = args.get("path") if isinstance(args.get("path"), str) else None
            calls.append((name, call["call_id"], command, path))
        return calls


_CODEX_CMD_RE = re.compile(r"""\bcmd["']?\s*:\s*(["'`])((?:\\.|(?!\1).)*)\1""", re.DOTALL)
_CODEX_PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add|Update) File: (.+)$", re.MULTILINE)
# Shorthand properties also supply a directory, but cannot be resolved here.
_CODEX_WORKDIR_KEY_RE = re.compile(r"""\bworkdir["']?\s*(?=:|[,}])""")
_CODEX_WORKDIR_RE = re.compile(
    r"""\bworkdir["']?\s*:\s*(["'])((?:\\.|(?!\1).)*)\1\s*(?=[,}])""", re.DOTALL
)
_JS_ESCAPE_RE = re.compile(
    r"\\(?:u\{([0-9a-fA-F]{1,6})\}|u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|(\r\n|.))", re.DOTALL
)
_JS_CONTROL = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
# A continuation poll names the handle it resumes: write_stdin(session_id) or wait(cell_id).
_CODEX_HANDLE_RE = re.compile(r"""\b(session|cell)_id["']?\s*:\s*["']?([\w.-]+)""")
# A yielded command that is never polled again (abandoned session, interrupted
# turn, Codex restart) stops counting as open after this long, so a cold
# follower can evict the extractor instead of retaining it indefinitely.
_YIELDED_TTL_S = 30 * 60
_SHELL_WRAPPERS = {"bash", "sh", "zsh", "dash"}


def _js_string(body: str) -> str:
    """The value of a JavaScript string literal, given the text between its quotes."""

    def char(m: re.Match[str]) -> str:
        if code := m[1] or m[2] or m[3]:
            return chr(int(code, 16)) if int(code, 16) <= sys.maxunicode else m[0]
        # A backslash at the end of a line joins it with the next one.
        return (
            "" if m[4] in ("\n", "\r\n", "\r", "\u2028", "\u2029") else _JS_CONTROL.get(m[4], m[4])
        )

    # An emoji may be written as two \\u escapes, which are one character together.
    text = _JS_ESCAPE_RE.sub(char, body)
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _codex_status(result: CodexResult) -> int | None:
    """Exit code of a cell. Any failure wins over the siblings that succeeded.

    A rejected entry counts even when a script may have printed it: a sibling's
    exit 0 must not publish a push or commit that never ran. So does a script that
    failed, since it may have thrown before its last command. Exit 0 says nothing
    when Codex cut lines out: a failure may be among them.
    """
    code: int | None = result.exit_code
    if code in (None, 0) and (result.rejected or result.script_failed):
        return 1
    if code == 0 and result.cut:
        return None
    return code


class CodexExtractor(Extractor):
    """Codex rollouts: ``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl``."""

    harness = "codex"

    def __init__(self, session: str, agent: str = "", subagent: bool = False) -> None:
        super().__init__(session, agent, subagent)
        # Running handle -> (the yielded call's pending entry, yield time), until
        # a poll resumes it. Entries expire: an abandoned or interrupted session
        # never sends the poll that would clear it, and a follower must not pin
        # the trajectory (and its state) forever on one unresumed command.
        self._yielded: dict[str, tuple[tuple[str, list[str], str | None, str | None], float]] = {}
        # Mixed poll-plus-command cells cannot attribute a new running handle
        # to either command. Keep their results out of handle carryover.
        self._mixed_calls: set[str] = set()
        # Pure polls waiting for their result retain a bounded lifetime too.
        self._poll_started: dict[str, float] = {}

    def _prune_yielded(self) -> None:
        cutoff = time.monotonic() - _YIELDED_TTL_S
        for handle in [h for h, (_, at) in self._yielded.items() if at < cutoff]:
            del self._yielded[handle]
        for call_id in [c for c, at in self._poll_started.items() if at < cutoff]:
            self._poll_started.pop(call_id)
            self._pending.pop(call_id, None)
            self._mixed_calls.discard(call_id)

    @property
    def has_open_calls(self) -> bool:
        self._prune_yielded()
        return bool(self._pending or self._yielded)

    def feed(self, rec: dict[str, Any]) -> list[AgentEvent]:
        rtype = rec.get("type")
        payload = rec.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        ts = rec.get("timestamp")
        if rtype == "session_meta":
            sid = payload.get("id")
            if isinstance(sid, str) and sid:
                self.session = sid
            return []
        if rtype == "turn_context" and isinstance(payload.get("cwd"), str):
            self.cwd = payload["cwd"]
            return []
        if rtype == "event_msg":
            if payload.get("type") == "task_complete":
                return [self._ev("turn_end", ts)]
            return []
        if rtype != "response_item":
            return []
        # A resume path must see the same TTL the retention check applies, or a
        # poll arriving after expiry still lands an abandoned command.
        self._prune_yielded()

        ptype = payload.get("type")
        call_id = payload.get("call_id") if isinstance(payload.get("call_id"), str) else None
        if ptype in ("function_call", "custom_tool_call", "local_shell_call"):
            name = str(
                payload.get("name") or ("local_shell" if ptype == "local_shell_call" else "")
            )
            raw = payload.get("arguments", payload.get("input", payload.get("action")))
            text = raw if isinstance(raw, str) else json.dumps(raw)
            command = self._command(text)
            ev, _ = self._tool(ts, name, command, call_id)

            workdir = self._workdir(text)
            if call_id in self._pending and workdir == "":
                # Mixed/partial workdirs cannot safely borrow the session repo.
                # Keep the call for error reporting, but suppress its landings.
                self._pending[call_id] = (name, [], None, None)
            elif call_id in self._pending and workdir:
                # Resolve relative tool workdirs against the turn, never this
                # follower process. Preserve that directory for this call only.
                if not os.path.isabs(workdir):
                    workdir = (
                        os.path.normpath(os.path.join(self.cwd, workdir)) if self.cwd else None
                    )
                if workdir:
                    self._pending[call_id] = (*self._pending[call_id][:3], workdir)
                else:
                    # A relative tool directory without a turn cwd is unknown.
                    self._pending[call_id] = (name, [], None, None)
            handles = {f"{k}:{v}" for k, v in _CODEX_HANDLE_RE.findall(text)}
            if call_id and len(handles) == 1 and next(iter(handles)) in self._yielded:
                # "Runs no command of its own" is a property of the call text,
                # not of its landing kinds: a non-landing command (``sleep
                # 600``) or one whose workdir was ambiguous has empty kinds yet
                # is still the cell's own command, and its result must not be
                # read as the resumed handle's.
                if command is None:
                    # A continuation poll: its result is the yielded command's result.
                    self._pending[call_id] = self._yielded.pop(handles.pop())[0]
                    self._poll_started[call_id] = time.monotonic()
                else:
                    # No resumed attribution from aggregate mixed-cell output.
                    # Preserve the original handle for a pure poll or expiry;
                    # missed landings defer to the existing reflog fallback.
                    self._mixed_calls.add(call_id)
                    self._poll_started[call_id] = time.monotonic()
            if name == "apply_patch":
                m = _CODEX_PATCH_PATH_RE.search(text)
                if m:
                    ev.detail["path"] = m.group(1).strip()
            return [ev]
        if ptype in ("function_call_output", "custom_tool_call_output") and call_id:
            result = decode_codex_result(payload.get("output"))
            code, text, running = _codex_status(result), result.text, result.handles
            self._poll_started.pop(call_id, None)
            mixed = call_id in self._mixed_calls
            self._mixed_calls.discard(call_id)
            if code is not None and code != 0:
                return self._result(ts, call_id, True, text)
            if running:
                # No success evidence yet. A single running handle is resumed by
                # a later poll with a new call id; carry the command over to it.
                # Several handles cannot be attributed to one poll: leave those
                # landings to reflogs rather than guessing.
                entry = self._pending.pop(call_id, None)
                if len(running) == 1 and entry is not None and not mixed:
                    self._yielded[next(iter(running))] = (entry, time.monotonic())
                return []
            if code is None:
                # Missing status proves neither success nor failure, whether
                # the command finished inline or after a continuation poll.
                # A cell can hide its exec result behind text("done"), and a
                # poll error can lack status too. Reflogs cover real landings.
                self._pending.pop(call_id, None)
                return []
            return self._result(ts, call_id, False, text)
        return []

    @staticmethod
    def _command(text: str) -> str | None:
        """Shell command(s) inside a call: JSON args, or the ``exec`` tool's JS source."""
        try:
            args = json.loads(text)
        except ValueError:
            args = None
        if isinstance(args, dict):
            cmd = args.get("cmd", args.get("command"))
            if isinstance(cmd, list):
                argv = [str(c) for c in cmd]
                # Legacy shell / local_shell_call: ["bash", "-lc", script].
                if (
                    len(argv) == 3
                    and os.path.basename(argv[0]) in _SHELL_WRAPPERS
                    and argv[1].startswith("-")
                    and argv[1].endswith("c")
                ):
                    return argv[2]
                return " ".join(argv)
            if isinstance(cmd, str):
                return cmd
        found = [_js_string(m.group(2)) for m in _CODEX_CMD_RE.finditer(text)]
        return "\n".join(found) if found else None

    @staticmethod
    def _workdir(text: str) -> str | None:
        """Return a shared workdir, None for default, or "" for ambiguous attribution."""
        try:
            args = json.loads(text)
        except ValueError:
            args = None
        if isinstance(args, dict):
            wd = args.get("workdir", args.get("working_directory"))
            return wd if isinstance(wd, str) and wd else None
        commands = list(_CODEX_CMD_RE.finditer(text))
        # Workdir-looking shell text is not a JS argument. Remove command
        # spans before scanning, but count the original commands for safety.
        workdir_text = _CODEX_CMD_RE.sub("", text)
        keys = list(_CODEX_WORKDIR_KEY_RE.finditer(workdir_text))
        if not keys:
            return None
        matches = list(_CODEX_WORKDIR_RE.finditer(workdir_text))
        # Expressions/templates are not statically known directories. Never
        # treat an explicit but undecodable workdir as the session default.
        if len(matches) != len(keys) or len(matches) != len(commands):
            return ""
        found = {_js_string(m.group(2)) for m in matches}
        if found == {""}:
            return None  # An empty workdir uses the default, as in JSON args.
        return found.pop() if len(found) == 1 else ""


EXTRACTORS: dict[str, type[Extractor]] = {
    e.harness: e for e in (ClaudeCodeExtractor, GptmeExtractor, CodexExtractor)
}
