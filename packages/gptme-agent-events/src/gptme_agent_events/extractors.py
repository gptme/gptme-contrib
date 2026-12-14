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
import time
from functools import lru_cache
from typing import Any

from gptme_sessions.shell_parse import command_repo_dir

from .classify import classify_tool, landing_kinds
from .event import AgentEvent, normalize_ts
from .remote import github_remote_slug

_COMMIT_LINE_RE = re.compile(r"^\[[^\]\n]*?\b([0-9a-f]{7,40})\]", re.MULTILINE)
_PR_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/\d+")
# A git push prints "To <remote>" before its ref update. A bare exit code is
# not evidence that a push happened.
_PUSH_EVIDENCE_RE = re.compile(r"^To \S+$", re.MULTILINE)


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
        m = _PR_URL_RE.search(output)
        if m:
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
    return detail


def landing_evidence(kind: str, output: str) -> bool:
    """Whether ``output`` itself proves that ``kind`` happened.

    A tool result's exit code says the *call* succeeded, not which command ran:
    a cell that runs a command of its own reports only that command's output, so
    a landing carried over from a yielded handle needs evidence of its own kind
    in the text before it may be reported.
    """
    if kind == "pr_open":
        return bool(_PR_URL_RE.search(output))
    if kind == "commit":
        return bool(_COMMIT_LINE_RE.search(output))
    if kind == "push":
        # A GitHub PR URL is evidence of pr_open, not of a push: `gh pr
        # create` prints one while the push it rode on may have been
        # rejected. Only push-shaped output ("To <remote>") proves it.
        return bool(_PUSH_EVIDENCE_RE.search(output))
    return False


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
                    out += self._result(
                        ts,
                        block["tool_use_id"],
                        bool(block.get("is_error")),
                        result_text(block.get("content")),
                        **sub,
                    )
        return out


# gptme tool-format calls: "@shell(call_abc): {json args}"
_GPTME_CALL_RE = re.compile(r"\n@(\w+)\(([^)\s]+)\):\s*(.*)", re.DOTALL)
# gptme markdown-format calls: ```shell / ```save path.py
_GPTME_FENCE_RE = re.compile(
    r"^```(\w+)(?:[ \t]+(\S+))?[^\n]*\n(.*?)^```", re.MULTILINE | re.DOTALL
)
# gptme's own result framing, outside the fenced stdout/stderr blocks: a tool
# exception ("Error executing tool ...") or a shell status line. Matching only
# there keeps a line like "error: ..." printed by a hook during a successful
# commit from turning the commit into an error.
_GPTME_FENCED_RE = re.compile(r"^```.*?^```[ \t]*$", re.MULTILINE | re.DOTALL)
_GPTME_STATUS_RE = re.compile(r"^(?:Return code: -?[1-9]\d*|Process interrupted\b)", re.MULTILINE)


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
                failed = gptme_result_failed(content)
                return self._result(ts, call_id, failed, content)
            return []
        if role != "assistant":
            return []

        out: list[AgentEvent] = []
        calls = self._tool_calls(content)
        for name, call_id, command, path in calls:
            ev, kinds = self._tool(ts, name, command, call_id)
            if ev.tool_class == "write" and path:
                ev.detail["path"] = path
            out.append(ev)
            if call_id is None:
                # Markdown-format results carry no call id to pair with, so
                # report landings when the call is made.
                out += self._landed(ts, name, kinds, command, self.cwd, "")
        if not calls:
            out.append(self._ev("turn_end", ts))
        return out

    @staticmethod
    def _tool_calls(content: str) -> list[tuple[str, str | None, str | None, str | None]]:
        calls: list[tuple[str, str | None, str | None, str | None]] = []
        for block in re.split(r"(?=\n@\w+\()", "\n" + content):
            m = _GPTME_CALL_RE.match(block)
            if not m:
                continue
            name, call_id, raw = m.group(1), m.group(2), m.group(3)
            try:
                args = json.loads(raw)
            except ValueError:
                args = {}
            args = args if isinstance(args, dict) else {}
            command = args.get("command") if isinstance(args.get("command"), str) else None
            if name == "gh" and command:
                command = "gh " + command
            path = args.get("path") if isinstance(args.get("path"), str) else None
            calls.append((name, call_id, command, path))
        if calls:
            return calls
        for m in _GPTME_FENCE_RE.finditer(content):
            lang, arg, body = m.group(1), m.group(2), m.group(3)
            if lang not in ("shell", "gh", "save", "append", "patch", "morph", "ipython", "tmux"):
                continue
            command = (
                body if lang in ("shell", "tmux") else ("gh " + body if lang == "gh" else None)
            )
            calls.append((lang, None, command, arg))
        return calls


_CODEX_CMD_RE = re.compile(r"""\bcmd["']?\s*:\s*(["'`])((?:\\.|(?!\1).)*)\1""", re.DOTALL)
_CODEX_EXIT_RE = re.compile(
    r"(?:exited with code|exit_code[\"']?\s*:|Exit code:)\s*(-?\d+)", re.IGNORECASE
)
_CODEX_PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add|Update) File: (.+)$", re.MULTILINE)
# Shorthand properties also supply a directory, but cannot be resolved here.
_CODEX_WORKDIR_KEY_RE = re.compile(r"""\bworkdir["']?\s*(?=:|[,}])""")
_CODEX_WORKDIR_RE = re.compile(
    r"""\bworkdir["']?\s*:\s*(["'])((?:\\.|(?!\1).)*)\1\s*(?=[,}])""", re.DOTALL
)
_CODEX_RUNNING_RE = re.compile(
    r"^(?:Script running with (cell) ID|Process running with (session) ID)\s+([\w.-]+)",
    re.MULTILINE,
)
# A continuation poll names the handle it resumes: write_stdin(session_id) or wait(cell_id).
_CODEX_HANDLE_RE = re.compile(r"""\b(session|cell)_id["']?\s*:\s*["']?([\w.-]+)""")
# A yielded command that is never polled again (abandoned session, interrupted
# turn, Codex restart) stops counting as open after this long, so a cold
# follower can evict the extractor instead of retaining it indefinitely.
_YIELDED_TTL_S = 30 * 60
_SHELL_WRAPPERS = {"bash", "sh", "zsh", "dash"}


def _codex_output(out: Any) -> tuple[int | None, bool, str]:
    """Decode a Codex tool result into (exit code, running, stdout)."""
    code, running, text, _ = _codex_decode(out)
    return code, running, text


def _codex_decode(out: Any) -> tuple[int | None, bool, str, set[str]]:
    """Decode status and stdout without hiding them inside an escaped JSON dump.

    An exec cell may return several text blocks containing JSON.stringify'd
    exec_command results. Any failure wins over sibling successes; any running
    command makes the cell's landing unknown, even if a sibling has finished.
    Also returns the handles (``session:<id>``/``cell:<id>``) still running.
    """
    blocks = out if isinstance(out, list) else [out]
    code: int | None = None
    running = False
    handles: set[str] = set()
    texts: list[str] = []
    for index, block in enumerate(blocks):
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            block = block["text"]
        text = block if isinstance(block, str) else json.dumps(block)
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        raw_code = None
        status_text = text
        if isinstance(data, dict) and any(
            k in data for k in ("exit_code", "output", "metadata", "session_id")
        ):
            raw_code = data.get("exit_code")
            if raw_code is None and isinstance(data.get("metadata"), dict):
                raw_code = data["metadata"].get("exit_code")
            if isinstance(data.get("output"), str):
                text = data["output"]
            block_running = raw_code is None and data.get("session_id") is not None
            running |= block_running
            if block_running:
                handles.add(f"session:{data['session_id']}")
            # Structured output is stdout, not fallback status framing. Keep
            # legacy status-only dicts usable when they have no stdout field.
            status_text = "" if block_running or "output" in data else text
        else:
            # Only the first raw block is tool framing. Later raw blocks are
            # script stdout; structured sibling results above still carry status.
            header = (
                re.split(r"^Output:\s*$", text, maxsplit=1, flags=re.MULTILINE)[0]
                if index == 0
                else ""
            )
            m_run = _CODEX_RUNNING_RE.search(header.lstrip())
            if m_run:
                running = True
                handles.add(f"{m_run.group(1) or m_run.group(2)}:{m_run.group(3)}")
            status_text = header
        block_code = None
        if not isinstance(raw_code, bool) and isinstance(raw_code, (int, str)):
            if re.fullmatch(r"-?\d+", str(raw_code).strip()):
                block_code = int(raw_code)
        if block_code is None:
            m = _CODEX_EXIT_RE.search(status_text)
            block_code = int(m.group(1)) if m else None
        if block_code is not None and code in (None, 0):
            code = block_code
        texts.append(text)
    return code, running, "\n".join(texts), handles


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
        # Poll call id -> (the handle it also resumes, that call's entry, the
        # kinds the cell's own command claims by its text), when the same cell
        # runs a command of its own: its result then has to cover both, which
        # it can only do for the kinds it proves itself.
        self._resumed: dict[
            str, tuple[str, tuple[str, list[str], str | None, str | None], frozenset[str]]
        ] = {}

    def _prune_yielded(self) -> None:
        cutoff = time.monotonic() - _YIELDED_TTL_S
        for handle in [h for h, (_, at) in self._yielded.items() if at < cutoff]:
            del self._yielded[handle]

    def _resumed_landed(self, ts: Any, call_id: str, output: str) -> list[AgentEvent]:
        """Landings of the yielded command a multi-command poll cell also resumed.

        The cell's exit code describes the cell's own command, not the yielded
        one: in a ``text(...)`` cell only its own command's output reaches the
        result. So a carried-over landing needs evidence of its own kind in the
        text, and a kind the cell's own command also claims is unattributable
        (a resumed commit and the cell's own commit share one commit line).
        Anything unproven stays yielded: a later poll on the same handle can
        still report it, where a guess would report a failure as landed.
        """
        resumed = self._resumed.pop(call_id, None)
        if resumed is None:
            return []
        handle, entry, own_kinds = resumed
        name, kinds, command, cwd = entry
        proven = [k for k in kinds if k not in own_kinds and landing_evidence(k, output)]
        if not proven:
            self._yielded[handle] = (entry, time.monotonic())
            return []
        return self._landed(ts, name, proven, command, cwd, output)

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
            # Kinds the cell's own command claims by its text, captured before
            # workdir ambiguity may blank the pending entry: an
            # ambiguous-workdir commit is still its own command and must stay
            # unattributable to a resumed command.
            if call_id is not None:
                own_kinds = frozenset(self._pending.get(call_id, ("", [], None, None))[1])
            else:
                own_kinds = frozenset()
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
                else:
                    # The cell runs a command of its own too, so its result may
                    # carry both. Keep its own entry and remember the resumed
                    # one, which lands only on evidence of its own kind.
                    handle = handles.pop()
                    self._resumed[call_id] = (handle, self._yielded.pop(handle)[0], own_kinds)
            if name == "apply_patch":
                m = _CODEX_PATCH_PATH_RE.search(text)
                if m:
                    ev.detail["path"] = m.group(1).strip()
            return [ev]
        if ptype in ("function_call_output", "custom_tool_call_output") and call_id:
            code, running, text, handles = _codex_decode(payload.get("output"))
            if code is not None and code != 0:
                # The cell's single error covers the failure; no landings, and
                # the resumed entry must not leak.
                self._resumed.pop(call_id, None)
                return self._result(ts, call_id, True, text)
            if running:
                # No success evidence yet. A single running handle is resumed by
                # a later poll with a new call id; carry the command over to it.
                # Several handles cannot be attributed to one poll: leave those
                # landings to reflogs rather than guessing.
                entry = self._pending.pop(call_id, None)
                resumed = self._resumed.pop(call_id, None)
                # Only one of the two may own the handle. When a cell both
                # resumed a command and ran one of its own, the single handle
                # cannot be attributed to either: leave both to reflogs.
                if len(handles) == 1 and (entry is None) != (resumed is None):
                    carried = entry if entry is not None else (resumed[1] if resumed else None)
                    assert carried is not None
                    self._yielded[handles.pop()] = (carried, time.monotonic())
                return []
            events = self._resumed_landed(ts, call_id, text)
            return events + self._result(ts, call_id, code is not None and code != 0, text)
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
        found = [m.group(2) for m in _CODEX_CMD_RE.finditer(text)]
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
        found = set()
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
        for m in matches:
            try:
                wd = (
                    json.loads('"' + m.group(2) + '"')
                    if m.group(1) == '"'
                    else re.sub(r"\\(['\\])", r"\1", m.group(2))
                )
            except ValueError:
                return ""
            found.add(wd)
        if found == {""}:
            return None  # An empty workdir uses the default, as in JSON args.
        return found.pop() if len(found) == 1 else ""


EXTRACTORS: dict[str, type[Extractor]] = {
    e.harness: e for e in (ClaudeCodeExtractor, GptmeExtractor, CodexExtractor)
}
