"""Extract GitHub PR/issue references and actions from normalized transcripts.

Single-source extractor over ``NormalizedMessage`` turns so all harnesses share
one implementation. Only assistant tool calls count; tool output is used solely
to confirm a paired call (via ``tool_call_id``) or recover the created PR/issue
number. Refs in user/system turns, tool output, or free-form body/heredoc text
(except ``Closes/Fixes/Resolves #N`` on bodies this session creates) are ignored.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable

from .shell_dirs import _subshell_spans, command_repo_dir
from .shell_parse import (
    _command_substitution_positions,
    _command_substitutions,
    _command_words,
    _gh_api_args,
    _gh_api_endpoint,
    _gh_api_writes,
    _mask_quoted,
    _mask_quoted_with_status,
    _mask_substitutions,
    _shell_tokens,
    _split_shell_segments,
    _strip_heredoc_bodies,
)
from .trajectory import _codex_output_metadata
from .transcript import NormalizedMessage, SessionTranscript

# Strongest-first action ranking.
ACTION_RANK: dict[str, int] = {
    "created": 12,
    "merged": 11,
    "pushed": 10,
    "closed": 9,
    "reopened": 8,
    "reviewed": 7,
    "commented": 6,
    "edited": 5,
    "checked_out": 4,
    "linked": 3,
    "ci": 2,
    "viewed": 1,
    "referenced": 0,
}

# Shell tool names across harnesses (Claude Code, Codex, gptme, agy, pi, grok).
_SHELL_TOOLS = frozenset(
    {
        "bash",
        "shell",
        "exec_command",
        "run_command",
        "run_shell_command",
        "run_terminal_command",
        "terminal",
        "execute_command",
    }
)

_FETCH_TOOLS = frozenset({"webfetch", "fetch", "read_url_content", "web_fetch"})

# Canonical GitHub ref patterns.
_GH_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(pull|issues)/(\d+)(?:[/?#][^\s'\"<>]*)?",
    re.IGNORECASE,
)
_GH_SLUG_REF_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b")
_GH_API_PATH_RE = re.compile(
    r"^/?repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(pulls|issues)/(\d+)(?:/(.*))?$",
    re.IGNORECASE,
)
_LINKED_REF_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+"
    r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)|#(\d+)|"
    r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:pull|issues)/(\d+))\b",
    re.IGNORECASE,
)
_REMOTE_SLUG_RE = re.compile(
    r"^(?:(?:https?|ssh|git|git\+ssh|ssh\+git)://)?(?:[^/@\s]+@)?github\.com[:/]"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
_REPO_FLAG_RE = re.compile(
    r"(?:(?:https?://)?(?:www\.)?github\.com/)?([a-z0-9_.-]+/[a-z0-9_.-]+?)(?:\.git)?/?",
    re.IGNORECASE,
)
_COMPOUND_WORDS = frozenset({"if", "for", "select", "while", "until", "case", "{"})
_REPO_ASSIGNMENT_RE = re.compile(r"\w=['\"]?[\w.:/-]+/[\w.-]+")
# Groups: ``-`` of ``<<-``, the quoting of the delimiter, the delimiter.
_CAT_HEREDOC_RE = re.compile(
    r"\$\(\s*cat[ \t]*<<(-?)[ \t]*(['\"\\]?)([A-Za-z0-9_.-]+)['\"]?[ \t]*\n"
)
_HEREDOC_MARKER_RE = re.compile(r"__REFS_HEREDOC_\d+__~")
# Stands for text only the shell knows. A body that contains it is not read.
_UNKNOWN_TEXT = "__REFS_PARAMETER__"
_CHECKOUT_BRANCH_RE = re.compile(r"Switched to (?:a new )?branch '([^']+)'")

# Flags whose values are free-form text (bodies, titles, commit messages) that
# must not produce `referenced` rows.
_BODY_VALUE_FLAGS = frozenset(
    {"-b", "--body", "-t", "--title", "-m", "--message", "-F", "--body-file", "-f", "--raw-field"}
)
_GH_PR_ACTION_MAP: dict[str, str] = {
    "create": "created",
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
_GH_ISSUE_ACTION_MAP: dict[str, str] = {
    "create": "created",
    "close": "closed",
    "reopen": "reopened",
    "comment": "commented",
    "edit": "edited",
    "view": "viewed",
}
# Subcommands whose body can legitimately link/close an issue.
_LINKING_SUBCOMMANDS = frozenset({"create", "comment", "edit"})


@dataclass(frozen=True)
class ParsedRef:
    """Canonical GitHub reference parsed from CLI input or command arguments."""

    repo: str  # lowercase owner/repo
    number: int
    kind: str  # "pr" | "issue" | "unknown"

    @property
    def canonical(self) -> str:
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class RefEvent:
    """One extracted GitHub reference action from a single assistant tool call."""

    repo: str | None  # lowercase owner/repo; None = unresolved
    number: int | None  # None on pushed branch rows
    branch: str | None  # set on pushed rows (and created/checked_out when known)
    kind: str  # "pr" | "issue" | "unknown"
    action: str  # key in ACTION_RANK
    ok: int | None  # 1 confirmed, 0 failed, None unconfirmed
    seq: int  # turn index in transcript.messages
    ts: str | None
    head_repo: str | None = None  # PR branch repository, distinct from its base repo


def parse_ref(text: str) -> ParsedRef | None:
    """Parse ``owner/repo#N`` or a GitHub PR/issue URL into a canonical ``ParsedRef``.

    Accepts ``/pull/N`` and ``/issues/N`` URLs with ``/files``, ``#issuecomment-...``,
    query strings, trailing slashes, and any case. Returns ``None`` if *text* does
    not match a valid GitHub ref.
    """
    s = text.strip()
    if not s:
        return None
    m = _GH_URL_RE.fullmatch(s)
    if m:
        repo = m.group(1).lower()
        kind = "pr" if m.group(2).lower() == "pull" else "issue"
        return ParsedRef(repo=repo, number=int(m.group(3)), kind=kind)
    m = _GH_SLUG_REF_RE.fullmatch(s)
    if m:
        return ParsedRef(repo=m.group(1).lower(), number=int(m.group(2)), kind="unknown")
    return None


def _remote_url_to_slug(url: str) -> str | None:
    m = _REMOTE_SLUG_RE.search(url.strip())
    return m.group(1).lower() if m else None


_PUSH_DEST_RE = re.compile(r"^To (\S+)\s*$", re.MULTILINE)


def _repo_from_push_output(output: str) -> str | None:
    """Return the single GitHub repo named by ``To <url>`` lines in ``git push`` output.

    ``None`` when no destination is printed or the output names several repos.
    """
    slugs = {_remote_url_to_slug(url) for url in _PUSH_DEST_RE.findall(output)}
    return slugs.pop() if len(slugs) == 1 else None


def _find_git_config(start_dir: Path) -> Path | None:
    """Locate the git config file for *start_dir* (supports normal repos and worktrees)."""
    cur = start_dir
    for _ in range(32):
        dot_git = cur / ".git"
        if dot_git.is_dir():
            cfg = dot_git / "config"
            return cfg if cfg.is_file() else None
        if dot_git.is_file():
            try:
                line = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return None
            if line.startswith("gitdir:"):
                gitdir = Path(line.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (cur / gitdir).resolve()
                # Linked worktree: commondir points to main .git dir
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    try:
                        rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                        common = (gitdir / rel).resolve()
                        cfg = common / "config"
                        if cfg.is_file():
                            return cfg
                    except OSError:
                        pass
                cfg = gitdir / "config"
                return cfg if cfg.is_file() else None
        if cur.parent == cur:
            return None
        cur = cur.parent
    return None


def resolve_repo_from_dir(
    directory: str | None,
    cache: dict[str, str | None] | None = None,
    *,
    preferred_remote: str | None = None,
) -> str | None:
    """Resolve lowercase ``owner/repo`` from a local git directory at index time.

    Prefers the remote marked ``gh-resolved = base`` (matching ``gh`` for forks),
    unless *preferred_remote* is explicitly requested (e.g. ``git push <remote>``).
    Falls back to ``origin`` if unambiguous. Returns ``None`` if the directory is
    missing, not a git repo, or ambiguous.
    """
    if preferred_remote and (slug := _remote_url_to_slug(preferred_remote)):
        return slug
    if not directory:
        return None
    cache_key = f"{directory}\0{preferred_remote or ''}"
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    result: str | None = None
    try:
        path = Path(directory).expanduser()
        if path.is_dir():
            cfg_path = _find_git_config(path)
            if cfg_path is not None:
                # Let Git parse its own multi-valued/valueless config. Keep the
                # first URL, matching `git remote get-url`, not the last one.
                config = subprocess.run(
                    ["git", "config", "--file", str(cfg_path), "--null", "--list"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=5,
                )
                remote_values: dict[str, dict[str, str]] = {}
                for entry in config.stdout.split("\0"):
                    key, _, value = entry.partition("\n")
                    if key.startswith("remote.") and "." in key[7:]:
                        rname, option = key[7:].rsplit(".", 1)
                        values = remote_values.setdefault(rname, {})
                        if option == "url":
                            values.setdefault(option, value)
                        else:
                            values[option] = value
                remotes: dict[str, tuple[str | None, str | None]] = {
                    name: (_remote_url_to_slug(values.get("url", "")), values.get("gh-resolved"))
                    for name, values in remote_values.items()
                }

                if preferred_remote:
                    result = (
                        remotes[preferred_remote][0]
                        if preferred_remote in remotes
                        else _remote_url_to_slug(preferred_remote)
                    )
                else:
                    # 1. Prefer remote marked gh-resolved = base
                    base_slugs = [
                        slug
                        for slug, gh_res in remotes.values()
                        if slug and gh_res and gh_res.strip().lower() == "base"
                    ]
                    if len(set(base_slugs)) == 1:
                        result = base_slugs[0]
                    elif "origin" in remotes and remotes["origin"][0]:
                        result = remotes["origin"][0]
                    else:
                        unique_slugs = {slug for slug, _ in remotes.values() if slug}
                        if len(unique_slugs) == 1:
                            result = next(iter(unique_slugs))
    except Exception:
        result = None

    if cache is not None:
        cache[cache_key] = result
    return result


def _shell_command_text(msg: NormalizedMessage) -> str | None:
    if msg.tool_input and isinstance(msg.tool_input, dict):
        for key in ("command", "cmd", "CommandLine", "content", "code", "input"):
            val = msg.tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return val
    if msg.content and msg.content.strip():
        return msg.content
    return None


def _extract_linked_refs(text: str, default_repo: str | None) -> list[tuple[str | None, int]]:
    """Extract ``Closes/Fixes/Resolves #N`` references from a created body."""
    out: list[tuple[str | None, int]] = []
    seen: set[tuple[str | None, int]] = set()
    for m in _LINKED_REF_RE.finditer(text):
        if m.group(1) and m.group(2):
            key: tuple[str | None, int] = (m.group(1).lower(), int(m.group(2)))
        elif m.group(3):
            key = (default_repo, int(m.group(3)))
        elif m.group(4) and m.group(5):
            key = (m.group(4).lower(), int(m.group(5)))
        else:
            continue
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _repo_flag_slug(value: str) -> str | None:
    """``owner/repo`` named by a ``-R`` value, or ``None`` when it does not say.

    ``gh`` also takes ``github.com/owner/repo`` and a URL. A shell variable
    (``-R "$REPO"``) or another host is unresolved, never a repo of that name.
    """
    m = _REPO_FLAG_RE.fullmatch(value)
    return m.group(1).lower() if m else None


def _times_set(cmd: str, name: str) -> int:
    """How often *cmd* sets a variable; a loop, ``read`` or ``unset`` counts as many times."""
    for segment in _split_shell_segments(cmd):
        words = _command_words(_mask_substitutions(segment, placeholder="$?"))
        if words[:1] == ["printf"] and len(words) > 1:
            destination = words[2:3] if words[1] == "-v" else [words[1].removeprefix("-v")]
            if words[1].startswith("-v") and any(
                "$" in word or re.fullmatch(rf"{re.escape(name)}(?:\[.*\])?", word)
                for word in destination
            ):
                return 2
        if words[:1] == ["read"] and any(
            re.fullmatch(rf"-[^-]*a{re.escape(name)}", word) for word in words[1:]
        ):
            return 2
        if words[:1] and words[0] in {"read", "readarray", "mapfile", "unset", "getopts"}:
            # Tokenization removes quotes around builtin destinations. Treat any
            # matching or unknown argument conservatively rather than interpret
            # all options; a dynamic destination could name any inferred repo.
            if any(
                "$" in word or re.fullmatch(rf"{re.escape(name)}(?:\[.*\])?", word)
                for word in words[1:]
            ):
                return 2
    # With no destination, read writes REPLY and mapfile/readarray write MAPFILE.
    # Conservatively invalidate those defaults for every call of their builtin.
    implicit_writers = {"REPLY": {"read"}, "MAPFILE": {"mapfile", "readarray"}}
    if name in implicit_writers and any(
        words[0] in implicit_writers[name]
        for segment in _split_shell_segments(cmd)
        if (words := _command_words(segment))
    ):
        return 2
    if re.search(
        rf"\b(?:(?:for|select)\s+|(?:read|readarray|mapfile|printf|unset|getopts)\b[^;|&\n]*\s){name}\b",
        cmd,
    ):
        return 2
    return len(re.findall(rf"(?<![\w$-]){name}(?:\[[^\]\n]*\])?\+?=", cmd))


def _in_subshell(following: list[str]) -> bool:
    """Whether the operators after a command put it in a pipeline or the background."""
    if following[0].startswith("|") and not following[0].startswith("||"):
        return True
    for operator in following:
        if operator.startswith("&") and not operator.startswith("&&"):
            return True  # `a && b &` runs all of the list in the background
        if not operator.startswith(("&&", "|")):
            return False
    return False


def _certain_repos(segments: list[str], cmd: str) -> list[dict[str, str]]:
    """Per segment, the variables it is certain to set to a plain ``owner/repo``.

    Only the one assignment of a name in *cmd* counts, and not one that may be
    skipped: after ``||`` or ``&&`` (even after a ``cd``), or anywhere
    after an ``if``, loop, ``case`` or ``{`` began, whether or not it has ended.
    One in a pipeline or in the background is set in a subshell and lost.
    """
    operators: list[str] = []  # operators[i] stands before segments[i], the last at the end
    end = 0
    for segment in segments:
        start = cmd.find(segment, end)
        operators.append(cmd[end:start].strip() if start >= 0 else "||")
        end = max(end, start + len(segment))
    operators.append(cmd[end:].strip())

    found: list[dict[str, str]] = []
    compound = False
    for i, segment in enumerate(segments):
        # A substitution result is unknown, not the literal repository suffix
        # SUBST. Use a placeholder that cannot pass repository validation.
        tokens = _shell_tokens(_mask_substitutions(segment, placeholder="$?"))
        compound = compound or not _COMPOUND_WORDS.isdisjoint(tokens)
        # Even ``cd && R=o/r`` may be skipped; a command after a later
        # semicolon/newline can still read the inherited value of R.
        skippable = (
            compound or operators[i].startswith(("|", "&&")) or _in_subshell(operators[i + 1 :])
        )
        repos: dict[str, str] = {}
        # Require actual shell assignments, not wrappers such as ``env R=o/r``
        # whose environment changes cannot persist into the next command.
        # The name and '=' must be unquoted too: "R=o/r" is a command name,
        # not an assignment, even though tokenization removes its quotes.
        raw_names = re.findall(
            r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=", _mask_quoted(_mask_substitutions(segment))
        )
        assignment_only = bool(tokens) and raw_names == [
            token.partition("=")[0] for token in tokens
        ]
        if assignment_only and not skippable and _REPO_ASSIGNMENT_RE.search(segment):
            for token in tokens:
                name, _, value = token.partition("=")
                if name.isidentifier() and _repo_flag_slug(value) and _times_set(cmd, name) == 1:
                    repos[name] = value
        found.append(repos)
    return found


def _expand_repos(text: str, repos: dict[str, str], *, mask_unknown: bool = False) -> str:
    """Expand known repos before tokenization removes shell quotes and escapes.

    Callers mask substitutions first: their bodies have their own quote scope.
    """
    out: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\" and quote != "'":
            out.append(text[i : i + 2])
            i += 2
            continue
        if char == quote:
            quote = None
        elif quote is None and char in "'\"":
            quote = char
        elif char == "$" and quote != "'":
            match = re.match(r"\$(?:\{(\w+)\}|(\w+))", text[i:], flags=re.ASCII)
            if match:
                value = repos.get(match[1] or match[2])
                out.append(
                    value if value is not None else _UNKNOWN_TEXT if mask_unknown else match[0]
                )
                i += len(match[0])
                continue
            if mask_unknown and i + 1 < len(text) and text[i + 1] in "{0123456789@*#?$!-":
                # Complex and special parameters are not evaluated. A body with
                # one is opaque, including defaults that themselves contain refs.
                out.append(_UNKNOWN_TEXT)
                i += 1
                continue
        out.append(char)
        i += 1
    return "".join(out)


def _lift_cat_heredocs(cmd: str, texts: dict[str, str]) -> str:
    """Replace each ``$(cat <<'EOF' ... )`` with one opaque word, its text kept in *texts*.

    This is how agents pass a body. The text is data, but its quotes and
    parentheses would mislead the shell parsing below. A body in which bash
    would still run a substitution stays as it is.
    """
    out: list[str] = []
    pos = 0
    while m := _CAT_HEREDOC_RE.search(cmd, pos):
        out.append(cmd[pos : m.start()])
        pos = m.end()
        # Earlier heredoc bodies have their own quote scope. Include the opener
        # in the stripped prefix so a match inside such a body is dropped too.
        executable = _mask_quoted(_strip_heredoc_bodies(cmd[: m.start() + 2]))
        if not executable.endswith("$("):
            out.append(m.group(0))
            continue
        tabs = r"\t*" if m.group(1) else ""
        delimiter = re.compile(rf"^{tabs}{re.escape(m.group(3))}\n", re.MULTILINE)
        end = delimiter.search(cmd, pos)
        closing = re.match(r"\s*\)", cmd[end.end() :]) if end else None
        text = cmd[pos : end.start()] if end else ""
        # The opener's executable check already excludes comments and quoted
        # examples. Inside this body, another `<<EOF` is only literal text.
        if (
            end is None
            or closing is None
            or (not m.group(2) and _command_substitutions(text, heredoc=True))
        ):
            out.append(m.group(0))
            continue
        if not m.group(2) and any(ch in text for ch in ("$", "`", "\\")):
            # Unquoted heredocs expand parameters/arithmetic and remove escaped
            # newlines. Keep the argument opaque, without trusting raw links.
            text = _UNKNOWN_TEXT
        # Only a quoted substitution preserves the text as one body argument.
        # An unquoted result undergoes field splitting and globbing; retain the
        # opaque argument but do not claim its complete text as a literal body.
        prefix = _strip_heredoc_bodies("".join(out))
        # A surrounding substitution starts a fresh shell quote context:
        # echo "$(gh ... --body $(cat ...))" does not quote the cat result.
        while True:
            enclosing = next(
                (
                    body
                    for start, body in _command_substitution_positions(prefix)
                    if start + (1 if prefix[start] == "`" else 2) + len(body) == len(prefix)
                ),
                None,
            )
            if enclosing is None:
                break
            prefix = enclosing
        quoted = _mask_quoted_with_status(prefix)[1]
        # A shell word, but never a valid repository component in flags, URLs
        # or API paths. Only body extraction may restore its literal contents.
        marker_id = len(texts)
        marker = f"__REFS_HEREDOC_{marker_id}__~"
        while marker in cmd or marker in texts:
            marker_id += 1
            marker = f"__REFS_HEREDOC_{marker_id}__~"
        if m.group(1):
            text = "\n".join(line.lstrip("\t") for line in text.split("\n"))
        texts[marker] = text.rstrip("\n") if quoted else _UNKNOWN_TEXT
        out.append(marker)
        pos = end.end() + closing.end()
    return "".join(out) + cmd[pos:]


def _is_plain_cat(substitution: str) -> bool:
    """Whether a substitution is only ``cat`` of files.

    Its output becomes an argument, so nothing of it can be mistaken for the
    output of the command around it. A redirect (``cat x >&2``) could be.
    """
    segments = [s for s in _split_shell_segments(substitution) if s.strip()]
    if len(segments) != 1 or _command_substitutions(segments[0]):
        return False
    words = _shell_tokens(segments[0])
    return words[:1] == ["cat"] and not any(set(w) <= set("();<>|&") for w in words)


def _parse_gh_flags(
    args: list[str],
) -> tuple[str | None, str | None, list[str], list[str], bool]:
    """Parse common ``gh pr/issue`` flags.

    Returns ``(repo_flag, head_flag, body_texts, positionals, stdin_body)``.
    """
    repo_flag: str | None = None
    head_flag: str | None = None
    bodies: list[str] = []
    positionals: list[str] = []
    stdin_body = False
    # Flags that take a value we should skip as positional.
    other_value_flags = frozenset(
        {
            "-B",
            "--base",
            "-a",
            "--assignee",
            "-l",
            "--label",
            "-r",
            "--reviewer",
            "-p",
            "--project",
            "-m",
            "--milestone",
            "--json",
            "-q",
            "--jq",
            "-t",
            "--template",
            "--add-label",
            "--remove-label",
            "--add-assignee",
            "--remove-assignee",
            "--add-reviewer",
            "--remove-reviewer",
            "--state",
            "--limit",
            "-L",
            "--search",
            "-S",
            "--author",
            "-A",
            "--app",
            "--match-head-commit",
        }
    )
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            positionals.extend(args[i + 1 :])
            break
        if tok in ("-R", "--repo") and i + 1 < n:
            repo_flag = args[i + 1].strip()
            i += 2
            continue
        if tok.startswith("--repo="):
            repo_flag = tok.split("=", 1)[1].strip()
            i += 1
            continue
        if tok in ("-H", "--head") and i + 1 < n:
            head_flag = args[i + 1].strip()
            i += 2
            continue
        if tok.startswith("--head="):
            head_flag = tok.split("=", 1)[1].strip()
            i += 1
            continue
        if tok in ("-b", "--body") and i + 1 < n:
            bodies.append(args[i + 1])
            i += 2
            continue
        if tok.startswith("--body="):
            bodies.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok in ("--body-file", "-F") and i + 1 < n:
            stdin_body = args[i + 1] == "-"
            i += 2
            continue
        if tok.startswith("--body-file=") or tok.startswith("-F"):
            stdin_body = tok in ("--body-file=-", "-F-")
            i += 1
            continue
        if tok in _BODY_VALUE_FLAGS and i + 1 < n:
            i += 2
            continue
        if any(tok.startswith(f + "=") for f in _BODY_VALUE_FLAGS):
            i += 1
            continue
        if tok in other_value_flags and i + 1 < n:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        positionals.append(tok)
        i += 1
    return repo_flag, head_flag, bodies, positionals, stdin_body


def _is_computed(branch: str) -> bool:
    """Whether the shell computes this name, so the branch is not known here."""
    return "$" in branch or "`" in branch or bool(_HEREDOC_MARKER_RE.search(branch))


def _parse_git_push(tokens: list[str]) -> tuple[str | None, str | None] | None:
    """Parse ``git [-C dir] push [opts] [remote] [refspec]`` -> ``(remote, branch)``."""
    if not tokens or tokens[0].rsplit("/", 1)[-1] != "git":
        return None
    # Skip git global options to find subcommand
    i = 1
    git_val_opts = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
    while i < len(tokens):
        t = tokens[i]
        if t.startswith("-"):
            i += 2 if t in git_val_opts else 1
            continue
        break
    if i >= len(tokens) or tokens[i] != "push":
        return None

    push_args = tokens[i + 1 :]
    if any(t in ("-n", "--dry-run", "--delete", "-d") for t in push_args):
        return None

    push_val_opts = {"--repo", "-o", "--push-option", "--receive-pack", "--exec"}
    positionals: list[str] = []
    j = 0
    while j < len(push_args):
        t = push_args[j]
        if t == "--":
            positionals.extend(push_args[j + 1 :])
            break
        if t.startswith("-"):
            j += 2 if t in push_val_opts else 1
            continue
        positionals.append(t)
        j += 1

    remote = positionals[0] if len(positionals) >= 1 else None
    branch: str | None = None
    if len(positionals) >= 2:
        refspec = positionals[1].lstrip("+")
        if ":" in refspec:
            _, dst = refspec.split(":", 1)
            branch = dst.removeprefix("refs/heads/") or None
        else:
            branch = refspec.removeprefix("refs/heads/") or None
    if branch and _is_computed(branch):
        return remote, None
    if branch in (None, "HEAD"):
        return None
    return remote, branch


def _extract_non_body_refs(
    tokens: list[str], heredocs: dict[str, str] | None = None
) -> list[ParsedRef]:
    """Find explicit ``owner/repo#N`` or GitHub URLs in CLI tokens outside body flags."""
    refs: list[ParsedRef] = []
    seen: set[tuple[str, int]] = set()
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in _BODY_VALUE_FLAGS:
            i += 2
            continue
        if any(tok.startswith(f + "=") for f in _BODY_VALUE_FLAGS):
            i += 1
            continue
        if any(marker in tok for marker in (heredocs or ())):
            i += 1
            continue
        for m in _GH_URL_RE.finditer(tok):
            repo = m.group(1).lower()
            kind = "pr" if m.group(2).lower() == "pull" else "issue"
            num = int(m.group(3))
            if (repo, num) not in seen:
                seen.add((repo, num))
                refs.append(ParsedRef(repo=repo, number=num, kind=kind))
        for m in _GH_SLUG_REF_RE.finditer(tok):
            repo = m.group(1).lower()
            num = int(m.group(2))
            if (repo, num) not in seen:
                seen.add((repo, num))
                refs.append(ParsedRef(repo=repo, number=num, kind="unknown"))
        i += 1
    return refs


def _stdin_heredoc(segment: str, bodies: dict[str, str]) -> str:
    """Literal heredoc text only when it remains the command's final stdin."""
    marker: str | None = None
    syntax = _mask_quoted(_mask_substitutions(segment))
    for match in re.finditer(
        r"__REFS_STDIN_\d+__|(?:(?<![^\s()])(?P<fd>\d+))?(?P<op>[<>]+)", syntax
    ):
        if match["op"] is None:
            if match[0] in bodies:
                marker = match[0]
        elif int(match["fd"] or ("0" if match["op"].startswith("<") else "1")) == 0:
            # A later file, here-string, or fd duplication/close supersedes it,
            # including an output redirect explicitly applied to descriptor 0.
            marker = None
    return bodies.get(marker, "") if marker is not None else ""


def _extract_from_shell(
    cmd: str,
    *,
    cwd: str | None,
    paired_result: NormalizedMessage | None,
    seq: int,
    ts: str | None,
    repo_cache: dict[str, str | None],
    last_pushed_branch: dict[str, str],
    shell_depth: int = 0,
    heredocs: dict[str, str] | None = None,
    repos: dict[str, str] | None = None,
) -> list[RefEvent]:
    """Extract RefEvents from one shell tool call."""
    # Preserve raw heredoc text only for linked-issue extraction on create/comment/edit.
    heredocs = {} if heredocs is None else heredocs
    stripped = _strip_heredoc_bodies(_lift_cat_heredocs(cmd, heredocs), heredocs)
    repos = {n: v for n, v in (repos or {}).items() if not _times_set(stripped, n)}
    # Keep parenthesized shell groups intact so their cwd/branch changes cannot
    # escape into later commands. Nested groups are handled by recursion.
    spans = _subshell_spans(stripped)
    groups = [
        (a, b)
        for a, b in spans
        if not any(x < a < b < y for x, y in spans) and (a == 0 or stripped[a - 1] not in "$<>")
    ]
    subshells = {}
    for a, b in sorted(groups, reverse=True):
        marker = f"__REFS_SUBSHELL_{a}__"
        subshells[marker] = stripped[a + 1 : b]
        stripped = stripped[:a] + marker + stripped[b + 1 :]
    segments = [s for s in _split_shell_segments(stripped) if s.strip()]
    if not segments:
        return []

    # Combined output has no per-command provenance. Do not recover creation
    # URLs (or checkout branches) from a result shared by multiple commands.
    # `--body "$(cat body.md)"` only builds an argument and prints nothing.
    if (
        len(segments) > 1
        or subshells
        or not all(
            stripped[start] == "$" and _is_plain_cat(sub)
            for start, sub in _command_substitution_positions(stripped)
        )
    ):
        paired_result = None

    # A multi-command shell call has only one final exit status, so individual
    # commands cannot inherit a blanket ok=1 or ok=0.
    if paired_result is None or len(segments) > 1:
        call_ok: int | None = None
    else:
        call_ok = 0 if paired_result.is_error else 1

    result_text = (
        (paired_result.tool_result or paired_result.content or "")
        if paired_result is not None
        else ""
    )

    events: list[RefEvent] = []
    # Track effective cwd across segments (handles `cd /path && gh pr view 12`).
    cur_cwd = cwd

    certain_repos = (
        _certain_repos(segments, stripped)
        if _REPO_ASSIGNMENT_RE.search(stripped)
        else [{} for _ in segments]
    )
    for seg, assigned in zip(segments, certain_repos):
        all_markers = [
            marker
            for marker in re.findall(r"__REFS_(?:STDIN|FD)_\d+__", _mask_substitutions(seg))
            if marker in heredocs
        ]
        stdin_body = _stdin_heredoc(seg, heredocs)
        for marker in all_markers:
            seg = seg.replace(marker, "")
        tokens = _shell_tokens(seg)
        command_words = _command_words(seg, keep_interpreter=True)
        if not tokens:
            continue
        if command_words and command_words[0] in subshells:
            if shell_depth < 8:
                events.extend(
                    _extract_from_shell(
                        subshells[command_words[0]],
                        cwd=cur_cwd,
                        paired_result=None,
                        seq=seq,
                        ts=ts,
                        repo_cache=repo_cache,
                        last_pushed_branch=last_pushed_branch.copy(),
                        shell_depth=shell_depth + 1,
                        heredocs=heredocs,
                        repos=repos,
                    )
                )
            # ``(a) cmd`` is a later ``case`` branch; a subshell only takes redirects.
            if command_words[1:] and not re.match(r"\d*([<>&]|$)", command_words[1]):
                repos.clear()
            continue

        # Substitutions execute in a child shell. Neither the outer command's
        # status/output nor a child's cwd/branch state belongs to the other.
        if shell_depth < 8:
            for start, sub in _command_substitution_positions(seg):
                # Assignment-only commands expand their assignments left to right.
                # A later assignment must not reach an earlier substitution.
                preceding = _shell_tokens(_mask_substitutions(seg[:start]))
                sub_repos = repos | {
                    name: repo for name, repo in assigned.items() if f"{name}={repo}" in preceding
                }
                events.extend(
                    _extract_from_shell(
                        sub,
                        cwd=cur_cwd,
                        paired_result=None,
                        seq=seq,
                        ts=ts,
                        repo_cache=repo_cache,
                        last_pushed_branch=last_pushed_branch.copy(),
                        shell_depth=shell_depth + 1,
                        heredocs=heredocs,
                        repos=sub_repos,
                    )
                )
        # Unknown commands may be shell functions; source/eval can also change
        # variables without a visible assignment. Keep inference only across
        # standard builtins whose parent-shell variable effects are known here.
        # ``case x in a) cmd`` is one segment, so look at the branch's command.
        # A ``(a)`` pattern was lifted like a subshell.
        runs = command_words
        while runs[:1] == ["case"]:
            end = next((i for i, w in enumerate(runs, 1) if w == ")" or w in subshells), len(runs))
            runs = _command_words(shlex.join(runs[end:]), keep_interpreter=True)
        forgets_repos = (
            bool(runs)
            and not assigned
            and Path(runs[0]).name != "gh"
            and runs[0]
            not in _COMPOUND_WORDS
            | {
                "fi",
                "done",
                "esac",
                "}",
                "gh",
                "cd",
                "echo",
                "printf",
                "read",
                "readarray",
                "mapfile",
                "unset",
                "getopts",
                "true",
                "false",
                "test",
                "[",
                ":",
                "exit",
            }
        )
        repos.update(assigned)
        expanded_seg = _expand_repos(_mask_substitutions(seg, placeholder="$?"), repos)
        # The shell expands a command's own arguments before it runs.
        if forgets_repos:
            repos.clear()
        command_words = _command_words(expanded_seg, keep_interpreter=True)

        # Only an executed cd changes the shell directory for later segments.
        # In particular, git -C is local to that invocation.
        if command_words and command_words[0] == "cd":
            cur_cwd = command_repo_dir(seg, cur_cwd)

        # Descend only into a shell's explicit -c script, never arbitrary arguments.
        if command_words and command_words[0].rsplit("/", 1)[-1] in {"bash", "sh", "zsh", "dash"}:
            if shell_depth >= 8:
                continue
            for i, word in enumerate(command_words[1:], 1):
                if not word.startswith("-"):
                    break
                if not word.startswith("--") and "n" in word:
                    break  # syntax-only shell invocation
                if not word.startswith("--") and "c" in word and i + 1 < len(command_words):
                    events.extend(
                        _extract_from_shell(
                            command_words[i + 1],
                            cwd=cur_cwd,
                            paired_result=paired_result if len(segments) == 1 else None,
                            seq=seq,
                            ts=ts,
                            repo_cache=repo_cache,
                            last_pushed_branch=last_pushed_branch,
                            shell_depth=shell_depth + 1,
                            heredocs=heredocs,
                        )
                    )
                    break
            continue

        seg_emitted_refs: set[tuple[str | None, int | None]] = set()

        # A branch-changing command invalidates earlier implicit-head evidence.
        if command_words and command_words[0].rsplit("/", 1)[-1] == "git":
            if any(word in {"switch", "checkout"} for word in command_words[1:]):
                last_pushed_branch.clear()

        # 1. Check `git push`
        push_info = _parse_git_push(command_words)
        if push_info is not None:
            remote, branch = push_info
            repo = resolve_repo_from_dir(
                command_repo_dir(seg, cur_cwd), repo_cache, preferred_remote=remote
            )
            # The checkout may be gone by index time (removed worktree). A result
            # paired with this single command names its destination; use that.
            if repo is None and paired_result is not None and len(segments) == 1:
                repo = _repo_from_push_output(result_text)
            events.append(
                RefEvent(
                    repo=repo,
                    number=None,
                    branch=branch,
                    kind="pr",
                    action="pushed",
                    ok=call_ok,
                    seq=seq,
                    ts=ts,
                )
            )
            # A push destination does not prove which branch is checked out.
            continue

        # 2. Check `gh api`
        api_args = (
            _gh_api_args(expanded_seg)
            if command_words and command_words[0].rsplit("/", 1)[-1] == "gh"
            else None
        )
        if api_args is not None:
            endpoint = _gh_api_endpoint(api_args)
            if endpoint:
                m = _GH_API_PATH_RE.match(endpoint)
                if m:
                    repo = m.group(1).lower()
                    kind = "pr" if m.group(2).lower() == "pulls" else "issue"
                    number = int(m.group(3))
                    suffix = (m.group(4) or "").lower()
                    if _gh_api_writes(api_args):
                        if suffix.startswith("merge"):
                            action = "merged"
                        elif suffix.startswith("reviews"):
                            action = "reviewed"
                        elif suffix.startswith("comments"):
                            action = "commented"
                        else:
                            action = "edited"
                    else:
                        action = "viewed"
                    events.append(
                        RefEvent(
                            repo=repo,
                            number=number,
                            branch=None,
                            kind=kind,
                            action=action,
                            ok=call_ok,
                            seq=seq,
                            ts=ts,
                        )
                    )
                    seg_emitted_refs.add((repo, number))
            continue

        # 3. Check `gh pr <subcmd>` / `gh issue <subcmd>`
        if len(command_words) >= 3 and command_words[0].rsplit("/", 1)[-1] == "gh":
            group = command_words[1]
            subcmd = command_words[2]
            action_map = (
                _GH_PR_ACTION_MAP
                if group == "pr"
                else _GH_ISSUE_ACTION_MAP
                if group == "issue"
                else None
            )
            if action_map is not None and subcmd in action_map:
                action = action_map[subcmd]
                kind = "pr" if group == "pr" else "issue"
                rest = command_words[3:]
                repo_flag, head_flag, _, positionals, reads_stdin = _parse_gh_flags(rest)
                # Preserve quote scope while marking unknown parameters. Restoring
                # a heredoc beside one cannot prove any literal linked reference.
                body_words = _command_words(_expand_repos(expanded_seg, {}, mask_unknown=True))
                _, _, bodies, _, _ = _parse_gh_flags(body_words[3:])
                default_repo = (
                    _repo_flag_slug(repo_flag)
                    if repo_flag
                    else resolve_repo_from_dir(cur_cwd, repo_cache)
                )
                if stdin_body and reads_stdin:
                    bodies.append(stdin_body)
                bodies = [
                    _HEREDOC_MARKER_RE.sub(lambda m: heredocs.get(m[0], m[0]), body)
                    for body in bodies
                ]
                bodies = [body for body in bodies if _UNKNOWN_TEXT not in body]

                if action == "created":
                    # Recover created ref from paired result URL. Without a paired
                    # result URL (e.g. agy has no tool_call_id), omit the creation row.
                    created_ref: ParsedRef | None = None
                    if paired_result is not None and not paired_result.is_error:
                        for m in _GH_URL_RE.finditer(result_text):
                            url_kind = "pr" if m.group(2).lower() == "pull" else "issue"
                            if url_kind == kind:
                                created_ref = ParsedRef(
                                    repo=m.group(1).lower(),
                                    number=int(m.group(3)),
                                    kind=url_kind,
                                )
                                break
                    if created_ref is not None:
                        head_repo = (
                            resolve_repo_from_dir(cur_cwd, repo_cache, preferred_remote="origin")
                            if kind == "pr"
                            else None
                        )
                        # Without --head, historical checkout state is unknown.
                        # Never infer it from a prior push's destination branch.
                        branch = head_flag if kind == "pr" else None
                        if branch and _is_computed(branch):
                            branch = head_repo = None
                        if branch and kind == "pr":
                            if ":" in branch:
                                owner, branch = branch.split(":", 1)
                                head_repo = f"{owner}/{created_ref.repo.split('/', 1)[1]}".lower()
                            else:
                                head_repo = resolve_repo_from_dir(
                                    cur_cwd, repo_cache, preferred_remote="origin"
                                )
                        events.append(
                            RefEvent(
                                repo=created_ref.repo,
                                number=created_ref.number,
                                branch=branch,
                                head_repo=head_repo,
                                kind=kind,
                                action="created",
                                ok=call_ok,
                                seq=seq,
                                ts=ts,
                            )
                        )
                        seg_emitted_refs.add((created_ref.repo, created_ref.number))
                    # Extract `linked` refs from --body (even if create failed or unconfirmed)
                    for body in bodies:
                        for lrepo, lnum in _extract_linked_refs(body, default_repo):
                            events.append(
                                RefEvent(
                                    repo=lrepo,
                                    number=lnum,
                                    branch=None,
                                    kind="issue",
                                    action="linked",
                                    ok=call_ok,
                                    seq=seq,
                                    ts=ts,
                                )
                            )
                    continue

                # Non-create gh pr/issue subcommand: target is first positional (number or URL)
                target_repo = default_repo
                target_num: int | None = None
                if positionals:
                    first = positionals[0]
                    parsed = parse_ref(first)
                    if parsed is not None:
                        target_repo = parsed.repo
                        target_num = parsed.number
                    elif first.lstrip("#").isdigit():
                        target_num = int(first.lstrip("#"))

                if target_num is not None:
                    branch = None
                    if action == "checked_out" and result_text:
                        bm = _CHECKOUT_BRANCH_RE.search(result_text)
                        if bm:
                            branch = bm.group(1)
                    events.append(
                        RefEvent(
                            repo=target_repo,
                            number=target_num,
                            branch=branch,
                            kind=kind,
                            action=action,
                            ok=call_ok,
                            seq=seq,
                            ts=ts,
                        )
                    )
                    seg_emitted_refs.add((target_repo, target_num))

                if subcmd in _LINKING_SUBCOMMANDS:
                    for body in bodies:
                        for lrepo, lnum in _extract_linked_refs(body, target_repo):
                            if (lrepo, lnum) != (target_repo, target_num):
                                events.append(
                                    RefEvent(
                                        repo=lrepo,
                                        number=lnum,
                                        branch=None,
                                        kind="issue",
                                        action="linked",
                                        ok=call_ok,
                                        seq=seq,
                                        ts=ts,
                                    )
                                )
                continue

        # 4. Fallback: explicit ref in command line outside body flags -> `referenced`
        for ref in _extract_non_body_refs(tokens, heredocs):
            if (ref.repo, ref.number) not in seg_emitted_refs:
                events.append(
                    RefEvent(
                        repo=ref.repo,
                        number=ref.number,
                        branch=None,
                        kind=ref.kind,
                        action="referenced",
                        ok=call_ok,
                        seq=seq,
                        ts=ts,
                    )
                )
                seg_emitted_refs.add((ref.repo, ref.number))

    return events


def _extract_from_mcp_or_fetch(
    msg: NormalizedMessage,
    *,
    paired_result: NormalizedMessage | None,
    seq: int,
) -> list[RefEvent]:
    """Extract RefEvents from web fetch or GitHub MCP tool calls."""
    tool = (msg.tool_name or "").lower()
    inp = msg.tool_input or {}
    call_ok = None if paired_result is None else (0 if paired_result.is_error else 1)

    if tool in _FETCH_TOOLS:
        url = inp.get("url") or inp.get("Url") or ""
        if isinstance(url, str):
            parsed = parse_ref(url)
            if parsed is not None:
                return [
                    RefEvent(
                        repo=parsed.repo,
                        number=parsed.number,
                        branch=None,
                        kind=parsed.kind,
                        action="viewed",
                        ok=call_ok,
                        seq=seq,
                        ts=msg.timestamp,
                    )
                ]
        return []

    if "github" in tool:
        owner = inp.get("owner")
        repo_name = inp.get("repo")
        repo = (
            f"{owner}/{repo_name}".lower()
            if isinstance(owner, str) and isinstance(repo_name, str) and owner and repo_name
            else None
        )
        num = inp.get("pull_number") or inp.get("issue_number") or inp.get("number")
        if isinstance(num, int) or (isinstance(num, str) and num.isdigit()):
            number = int(num)
            kind = "pr" if "pull" in tool or "pull_number" in inp else "issue"
            # Match operation verbs, not object nouns: get_*_reviews and
            # get_*_comments inspect existing activity, they do not submit it.
            operation = re.split(r"[._]", tool)
            if "merge" in operation:
                action = "merged"
            elif any(verb in operation for verb in ("create", "submit", "add")):
                action = (
                    "reviewed"
                    if "review" in operation
                    else "commented"
                    if "comment" in operation
                    else "created"
                )
            elif any(verb in operation for verb in ("update", "edit")):
                action = "edited"
            else:
                action = "viewed"
            return [
                RefEvent(
                    repo=repo,
                    number=number,
                    branch=None,
                    kind=kind,
                    action=action,
                    ok=call_ok,
                    seq=seq,
                    ts=msg.timestamp,
                )
            ]
    return []


def extract_refs(
    messages: Iterable[NormalizedMessage],
    *,
    default_cwd: str | None = None,
    repo_cache: dict[str, str | None] | None = None,
) -> list[RefEvent]:
    """Extract GitHub ref events from a sequence of ``NormalizedMessage`` turns."""
    msg_list = list(messages)
    cache = repo_cache if repo_cache is not None else {}

    # Index tool_result messages strictly by tool_call_id.
    results_by_id: dict[str, NormalizedMessage] = {}
    for m in msg_list:
        if m.role == "tool_result" and m.tool_call_id:
            results_by_id[m.tool_call_id] = m

    events: list[RefEvent] = []
    last_pushed_branch: dict[str, str] = {}

    for seq, msg in enumerate(msg_list):
        if msg.role != "assistant" or not msg.tool_name:
            continue
        paired = results_by_id.get(msg.tool_call_id) if msg.tool_call_id else None
        tool_lower = msg.tool_name.lower()
        if paired is not None and tool_lower in {"exec", "exec_command"}:
            _, exit_code = _codex_output_metadata(
                paired.tool_result or paired.content or "",
                allow_legacy_exec_command=tool_lower == "exec_command",
            )
            if re.search(
                r"Process running with session ID \d+", paired.tool_result or paired.content or ""
            ):
                paired = None  # async acknowledgment is not a completed command
            elif exit_code is not None:
                paired = replace(paired, is_error=paired.is_error or exit_code != 0)

        if tool_lower == "exec":
            raw = (msg.tool_input or {}).get("raw", "")
            if not isinstance(raw, str):
                continue
            invocations = list(re.finditer(r"tools\.exec_command\s*\(\s*", raw))
            for i, invocation in enumerate(invocations):
                end = invocations[i + 1].start() if i + 1 < len(invocations) else len(raw)
                source = raw[invocation.end() : end]
                # Match JSON string-valued properties, including JS's unquoted
                # property names, without treating the JavaScript itself as shell.
                properties = {}
                for key in ("cmd", "workdir"):
                    match = re.search(rf'(?:"{key}"|\b{key})\s*:\s*("(?:[^"\\]|\\.)*")', source)
                    if match:
                        try:
                            properties[key] = json.loads(match.group(1))
                        except (json.JSONDecodeError, ValueError):
                            pass
                if "cmd" in properties:
                    events.extend(
                        _extract_from_shell(
                            properties["cmd"],
                            cwd=properties.get("workdir") or msg.cwd or default_cwd,
                            paired_result=paired if len(invocations) == 1 else None,
                            seq=seq,
                            ts=msg.timestamp,
                            repo_cache=cache,
                            last_pushed_branch=last_pushed_branch,
                        )
                    )
        elif tool_lower in _SHELL_TOOLS:
            cmd = _shell_command_text(msg)
            if cmd:
                events.extend(
                    _extract_from_shell(
                        cmd,
                        cwd=msg.cwd or default_cwd,
                        paired_result=paired,
                        seq=seq,
                        ts=msg.timestamp,
                        repo_cache=cache,
                        last_pushed_branch=last_pushed_branch,
                    )
                )
        else:
            events.extend(_extract_from_mcp_or_fetch(msg, paired_result=paired, seq=seq))

    return events


def extract_transcript_refs(
    transcript: SessionTranscript,
    *,
    repo_cache: dict[str, str | None] | None = None,
) -> list[RefEvent]:
    """Convenience wrapper extracting refs from a ``SessionTranscript``."""
    return extract_refs(
        transcript.turns,
        default_cwd=transcript.project,
        repo_cache=repo_cache,
    )
