"""Per-session subagent summary derived from parent + child trajectories.

Compute a ``subagent_summary`` dict from an already-resolved
:class:`~gptme_sessions.transcript.SessionTree` (or equivalent parent/child
records). Supports Claude Code subagents and Agent Teams teammates, native
``gptme`` sibling subagents, native ``agy`` subagents and ``/swarm`` workers,
and Codex child rollouts (``thread_spawn.parent_thread_id``). The classifier
and wait/concurrency metrics preserve the 2026-09-10 analysis port
(``scripts/analysis/subagent_usage.py``).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable

from .gptme_tool_calls import message_calls

# ---------------------------------------------------------------------------
# read-only vs acting classifier (ported from the 2026-09-10 analysis)
# ---------------------------------------------------------------------------
# A command segment starts at ^, after ; & | ( or $( — so
# `sed -n '1,9p' bin/git-safe-commit` (reading a script) is not a commit,
# while `cd X && git-safe-commit ...` is.
_SEG = (
    r"(?:^|[;&|(\n]|\$\()\s*(?:sudo\s+|env\s+\S+\s+|uv\s+run\s+|python3?\s+|"
    r"bash\s+|timeout\s+\S+\s+|nice\s+\S*\s*|xargs\s+\S*\s*)*"
)
_STRONG_RE = re.compile(
    "(?x)"
    + _SEG
    + r"""(?:
    git\s+(?:-C\s+\S+\s+)?(commit|push|merge|rebase|cherry-pick|reset|stash|am|apply|
        worktree\s+(add|remove|prune)|checkout\s+-b|switch\s+-c|branch\s+-[dD]|tag\s|rm\s|mv\s)(?![\w-])
  | git\s+(?:-C\s+\S+\s+)?add\s
  | git-safe-commit\b | git-safe-push-master\b
  | gh\s+(pr\s+(create|merge|close|edit|comment|review|ready|checkout)
          | issue\s+(create|close|edit|comment|reopen|transfer)
          | release\s+create
          | api\b(?!\s+graphql\b)(?![^|;\n]*-X\s*GET)(?=[^|;\n]*(?:-X\s*(?:POST|PUT|PATCH|DELETE)|--method\s*(?:POST|PUT|PATCH|DELETE)|\s-[fF]\s|--input\b)))
  | gptodo\s+(edit|add|set|new|create|archive|generate-queue)
  | (?:\S*/)?coordination\s+work-(claim|complete) | (?:\S*/)?claim-github-issue\.py | (?:\S*/)?vent\.py
  | (?:\S*/)?schedule-recheck\.sh | (?:\S*/)?[\w-]*remember\.py | gptme-util\s+memory\s+(save|supersede)
  | (?:pip|uv)\s+(install|add|remove|sync|tool\s+install) | npm\s+(install|run|ci)\b | pnpm\s | yarn\s
  | systemctl\s+(--user\s+)?(start|stop|restart|enable|disable|reload|kill|reset-failed)
  | pkill\b | kill\s+-?\d | crontab\s
  | make\s+(format|install|build|deploy)\b | ruff\s+[^|]*--fix | prek\s+run[^|]*(?:--fix|format)
  | curl\s(?=[^|;\n]*(?:-X\s*(?:POST|PUT|PATCH|DELETE)|\s-d\s|--data\b|--upload-file))
  | agent-msg\s+send | gptmail\s+\S*\s*send
)"""
)
_GH_GRAPHQL_RE = re.compile(_SEG + r"gh\s+api\s+graphql\b")
_GH_GRAPHQL_ANY_RE = re.compile(r"\bgh\s+api\s+graphql\b")
_GRAPHQL_READ_RE = re.compile(r"(?:\s|\#[^\n]*\n)*(?:query\b|\{|fragment\b)")
# Ignore assignment stubs such as ``os.makedirs=lambda *a, **k: None``
# (production false positive, 2026-12-03). Keep references: map/partial can
# invoke these functions without a call immediately after their names.
_PY_WRITE_RE = re.compile(
    r"""(?x)open\(\s*[^)]*,\s*['"](?:w|a|wb|ab)['"] | \.write_text\( | \.write_bytes\(
      | \bshutil\.(copy\w*|move|rmtree)(?!\w|\s*=(?!=))
      | \bos\.(remove\w*|rename\w*|unlink|makedirs)(?!\w|\s*=(?!=))
      | \.unlink\( | \.mkdir\("""
)
_FILEOPS_RE = re.compile(
    _SEG
    + r"(?:rm|mv|cp|mkdir|touch|chmod|chown|ln|rmdir|truncate|tee|install)\s|\bsed\s+-i|\bcat\s*>"
)
_DEVNULL_CAT_RE = re.compile(r"\bcat\s*>>?\s*/dev/null(?![\w./-])")
_DOWNLOAD_RE = re.compile(r"\bcurl\s[^|;]*\s(?:-o|--output)\s+(\S+)|\bwget\s[^|;]*\s-O\s+(\S+)")
_QUOTED_RE = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"")
# A quoted ``query=`` value, a GraphQL document given in the command itself
# (group 1 or 2), is matched first so its closing quote cannot open the next match.
_QUOTED_OR_QUERY_RE = re.compile(
    r"""\bquery=(?:'([^']*)'|"((?:[^"\\]|\\.)*)")|'[^'\n]*'|"[^"\n]*\""""
)
# Inside double quotes the shell still expands ``$VAR``, ``$(...)`` and ``` ` ```,
# so the document that is sent is not the one visible in the command.
_SHELL_EXPANSION_RE = re.compile(r"(?<!\\)(?:\\\\)*(?:\$|`)")
# User-agnostic home dir — contrib must not hardcode an agent username.
_HOME_DIR = r"(?:~|/home/[^/]+)"
_CD_SCRATCH_RE = re.compile(
    r"\bcd\s+(?:/tmp(?:/(?!(?:worktrees)/)\S*|(?=\s|$))|\$SCRATCH|\"?\$D\b|"
    + _HOME_DIR
    + r"/\.cache/|/dev/shm/|"
    + _HOME_DIR
    + r"/\.claude/projects/\S+/tool-results)"
)
_ABS_REPO_PATH_RE = re.compile(
    r"(?<![\w./-])("
    + _HOME_DIR
    + r"/(?!\.cache|\.claude/projects/\S+/tool-results)"
    + r"|\$REPO_ROOT|/tmp/worktrees/)"
)
_PRELUDE_RE = re.compile(
    r"REPO_ROOT=\$\(git rev-parse --show-toplevel\)|cd\s+(?:\$REPO_ROOT|"
    + _HOME_DIR
    + r"/\S+)\s*(?:&&|;)?"
)
_REDIRECT_RE = re.compile(
    r"(?<![0-9&<>=!])>{1,2}(?!=)\s*(?!&|/dev/null|/dev/stderr)"
    r"((?:[~$/.]|\w+[/.])[^\s;|&)>\]'\"]*)"
)
_SCRATCH_PATH_RE = re.compile(
    r"^(/tmp/(?!worktrees/)|/dev/shm/|/run/user/|"
    + _HOME_DIR
    + r"/\.cache/"
    + r"|\$SCRATCH|\$\{?TMP|\$OUT\b|\$T\b|\$D\b)"
)
_NONSCRATCH_PATH_RE = re.compile(
    r"(?<![\w./-])(/tmp/worktrees/|" + _HOME_DIR + r"/(?!\.cache)|\$REPO_ROOT|\$REPO\b|"
    r"\./|journal/|tasks/|knowledge/|lessons/|state/|scripts/"
    r"|packages/|gptme-contrib/)"
)
_QUOTED_TARGET_RE = re.compile(r"(?<![0-9&<>=!])>{1,2}\s*[\"']([^\"'\n]+)[\"']")
# Everything after a fileop match up to the next shell separator is that
# command's operand list.
_FILEOP_SEGMENT_END_RE = re.compile(r"[;&|\n)]")
# Only known argument-free flags may disappear from a scratch-only proof.
# Unknown options can carry destinations, including short forms like -tDIR.
_FILEOP_SAFE_OPTIONS = {
    "-p",
    "-r",
    "-R",
    "-f",
    "-rf",
    "-fr",
    "--parents",
    "--recursive",
    "--force",
}
_HEREDOC_RE = re.compile(r"(?<!<)<<(-?)\s*([\"']?)([A-Za-z_]\w*)\2(?=\s|[;&|<>()]|$)")
# Shell consumers retain shell evidence. For Python evidence, erase bodies
# only for simple known data consumers: unknown executables may run stdin
# (uv run --script -, pypy3, or a wrapper with an arbitrary name).
_SHELL_CONSUMER_RE = re.compile(r"\b(?:ba|z|da|k|a)?sh\b|\bssh\b|\beval\b|\bsource\b")
_DATA_CONSUMER_RE = re.compile(r"\s*(?:cat|tee)\s+[^;&|()]*")
# Even backslash pairs leave the expansion active; an odd backslash escapes it.
_HEREDOC_SUBSTITUTION_RE = re.compile(r"(?<!\\)(?:\\\\)*(\$\(|`)")


def _heredoc_substitutions(body: str) -> Iterable[str]:
    """Keep expansions separate: quotes between them are data, not shell syntax."""
    pos = 0
    while match := _HEREDOC_SUBSTITUTION_RE.search(body, pos):
        start = i = match.end()
        backtick = match.group(1) == "`"
        quotes: list[tuple[str, int | None]] = []
        cases: list[int] = []
        pattern_ends: list[int] = []
        quote = ""
        while i < len(body):
            char = body[i]
            if char == "\\" and quote != "'":
                i += 2
                continue
            if backtick:
                if char == "`":
                    break
            elif char == quote:
                quote = ""
            elif quote != "'" and body.startswith("$(", i):
                quotes.append((quote, i + 2))
                quote = ""
                i += 2
                continue
            elif not quote:
                if char == "#" and (i == start or body[i - 1] in " \t\n;&|()<>"):
                    # Comments cannot close a substitution or change its quote
                    # context. Blank them without shifting nested offsets or
                    # allowing their literal text to become mutation evidence.
                    end = body.find("\n", i)
                    if end < 0:
                        end = len(body)
                    body = body[:i] + " " * (end - i) + body[end:]
                    i = end
                    continue
                # A case pattern's ')' is not a substitution terminator.
                # Track case scopes at their parenthesis depth, not quoted
                # occurrences of the words in printf/echo data.
                word = re.match(r"(?:case|esac)\b", body[i:]) if char in "ce" else None
                if word and (i == start or body[i - 1] in " \t\n;&|("):
                    if word.group() == "case":
                        cases.append(len(quotes))
                    elif cases and cases[-1] == len(quotes):
                        cases.pop()
                    i += len(word.group())
                    continue
                if char in "\"'":
                    quote = char
                elif char == "(":
                    quotes.append((quote, None))
                elif char == ")":
                    if cases and cases[-1] == len(quotes):
                        # Put the arm on a command boundary for the regex
                        # classifier, including single-line `x) touch ...`.
                        pattern_ends.append(i)
                    else:
                        if not quotes:
                            break
                        quote, nested_start = quotes.pop()
                        if nested_start is not None:
                            # The outer double quotes do not make a nested
                            # command substitution literal shell data.
                            yield body[nested_start:i]
            i += 1
        # An unclosed/unsupported expansion stays conservative, not invisible.
        retained = body[start:i]
        for end in reversed(pattern_ends):
            retained = retained[: end - start + 1] + "\n" + retained[end - start + 1 :]
        yield retained
        pos = i + 1


def _strip_heredoc_bodies(cmd: str, *, keep_python: bool = False) -> str:
    """Drop heredoc bodies that are data, not shell, from ``cmd``.

    ``python3 - <<'PY' ... PY`` passes program text on stdin, so a ``>`` in the
    Python source (``s.startswith(('>', 'E '))``) is not a shell redirect.
    Bodies fed to a shell (``bash <<EOF``, ``ssh host <<EOF``) are kept.
    ``keep_python`` retains stdin for Python write detection unless the header
    is a simple known data consumer, without exposing Python comparison
    operators to shell redirect detection.
    Unquoted data heredocs still execute command substitutions. Keep those
    separately from the literal text, whose quotes do not suppress expansion.
    This is a best-effort classifier, not a full shell parser.
    """
    lines = cmd.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        # Inspect a continued command as one header, not independent physical
        # lines. Only join here: quoted heredoc bodies must keep their newlines.
        while i < len(lines) and (len(line) - len(line.rstrip("\\"))) % 2:
            line = line[:-1] + lines[i]
            i += 1
        out.append(line)
        quoted = [q.span() for q in _QUOTED_RE.finditer(line)]
        comment = next(
            (
                pos
                for pos, char in enumerate(line)
                if char == "#"
                and (pos == 0 or line[pos - 1].isspace())
                and not any(a <= pos < b for a, b in quoted)
            ),
            len(line),
        )
        heredocs = [
            m
            for m in _HEREDOC_RE.finditer(line[:comment])
            if not any(a <= m.start() < b for a, b in quoted)
        ]
        # Quoting the executable does not stop it consuming shell input.
        header = _QUOTED_RE.sub(lambda q: q.group()[1:-1], line)
        # With a trailing pipe the heredoc precedes the rest of the pipeline;
        # its consumer can be after the delimiter. Keep this unsupported shape
        # conservatively rather than hiding an executed body.
        if (
            not heredocs
            or _SHELL_CONSUMER_RE.search(header)
            or (keep_python and not _DATA_CONSUMER_RE.fullmatch(header[:comment]))
            or header[:comment].rstrip().endswith("|")
        ):
            continue
        for m in heredocs:
            strip_tabs, delim = m.group(1) == "-", m.group(3)
            body_lines: list[str] = []
            body_start = i
            while i < len(lines):
                body = lines[i]
                i += 1
                # Unquoted heredocs fold escaped newlines before testing the
                # delimiter: EO\\\nF closes EOF, exposing following commands.
                while (
                    not m.group(2) and i < len(lines) and (len(body) - len(body.rstrip("\\"))) % 2
                ):
                    body = body[:-1] + lines[i]
                    i += 1
                if strip_tabs:
                    body = body.lstrip("\t")
                if body == delim:
                    break
                body_lines.append(body)
            else:
                # Unsupported/malformed input must not erase later evidence.
                out.extend(lines[body_start:])
                return "\n".join(out)
            if not m.group(2):
                out.extend(_heredoc_substitutions("\n".join(body_lines)))
            out.append(delim)
    return "\n".join(out)


_CD_ANY_RE = re.compile(r"(?:^|[;&|]\s*)cd\s+(\S+)", re.M)

_CC_WRITE_TOOLS = {"Write", "Edit", "NotebookEdit", "MultiEdit"}
_ACTIVE_GAP_CAP_S = 15 * 60
_NOTIF_RE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
_NOTIF_TAGS = {
    k: re.compile(rf"<{k}>(.*?)</{k}>", re.S)
    for k in (
        "task-id",
        "tool-use-id",
        "status",
        "summary",
        "result",
        "subagent_tokens",
        "tool_uses",
        "duration_ms",
    )
}

# Transcript sentinels used when session-records are not available (run.sh
# preambles). Order matters: first match wins.
_KIND_RULES: tuple[tuple[str, str], ...] = (
    ("project monitoring session", "pm"),
    ("pm-react", "pm"),
    ("SESSION_SENTINEL", "autonomous"),
    ("autonomous work session", "autonomous"),
    ("focused task in a worktree", "worker"),
    ("strategic idea generator", "oneshot"),
    ("Reply with exactly", "oneshot"),
)

EMPTY_SUMMARY: dict[str, Any] = {
    "subagents_total": 0,
    "teammates_total": 0,
    "subagents_depth_max": 0,
    "subagents_max_concurrent": 0,
    "subagents_readonly": 0,
    "subagents_scratch": 0,
    "subagents_acting": 0,
    "subagent_tokens_total": 0,
    "subagent_usage_by_model": {},  # replaced per call in empty_summary()
    "subagent_seconds_total": 0,
    "subagent_tool_output_bytes": 0,
    "subagent_report_bytes": 0,
    "subagent_resumes": 0,
    "spawns_parent_kept_working": 0,
    "spawns_total": 0,
    "parent_idle_max_seconds": 0,
    "active_seconds": 0,
    "session_kind": "unknown",
}


def empty_summary() -> dict[str, Any]:
    """Zeroed summary dict (always the same keys)."""
    s = dict(EMPTY_SUMMARY)
    s["subagent_children"] = []  # mutable — always allocate fresh, never in the constant
    s["subagent_usage_by_model"] = {}
    return s


def _fileop_operands(unq: str) -> list[str] | None:
    """Return known path operands, or None when a scratch proof is unsafe.

    Quotes have already been elided: their contents may name a target, so
    never silently discard them. Unknown options may also carry destinations.
    Heredoc delimiters, unlike paths, are skipped with their marker.
    """
    operands: list[str] = []
    for m in _FILEOPS_RE.finditer(unq):
        tail = _FILEOP_SEGMENT_END_RE.split(unq[m.end() :], 1)[0]
        segment_operands: list[str] = []
        skip_delimiter = False
        for token in tail.split():
            if skip_delimiter:
                skip_delimiter = False
                continue
            if token.startswith("<<"):
                skip_delimiter = token in ("<<", "<<-")
                continue
            # Only literal operands can prove an absolute scratch target.
            # Expansions/globs may introduce traversal or follow paths outside
            # scratch; escaped characters can hide a literal '..' component.
            if "''" in token or any(char in token for char in "$`\\{}*?[]"):
                return None
            if token.startswith("-"):
                if token not in _FILEOP_SAFE_OPTIONS:
                    return None
                continue
            if token in (">", ">>", "<"):
                continue
            segment_operands.append(token)
        if not segment_operands or skip_delimiter:
            return None
        operands.extend(segment_operands)
    return operands


def _graphql_only_reads(cmd: str) -> bool:
    """Whether every ``gh api graphql`` call in ``cmd`` shows a query and no mutation.

    A document from a file, stdin or a variable cannot be seen here, so such a
    call still counts as a write — and so does a double-quoted document holding a
    ``$`` or a backtick, which the shell expands. Each call is judged on its own segment of the
    command: a ``query=`` that belongs to another command (``echo query='{a}'``)
    is not the document of the call next to it.
    """
    if re.search(r"\bmutation\b", cmd):
        return False
    documents: list[str] = []
    expanded: set[int] = set()

    def hide(m: re.Match[str]) -> str:
        if m.group(1) is None and m.group(2) is None:
            # A quoted string elsewhere: its contents are not commands. A whole
            # quoted ``'query=…'`` argument stays visible as a second document.
            return "query=''" if m.group(0)[1:].startswith("query=") else "''"
        document = m.group(1) if m.group(1) is not None else m.group(2)
        if m.group(2) is not None and _SHELL_EXPANSION_RE.search(document):
            # Double quotes do not stop ``$`` or ``` ` ```: the sent document may
            # hold a mutation this scan cannot see.
            expanded.add(len(documents))
        documents.append(document)
        return f"query=<doc{len(documents) - 1}>"

    # Blank every quoted string except a ``query=`` value, so a document that
    # only sits inside quoted text (``echo "gh api graphql -f query='{a}'"``)
    # cannot stand in for the document of a real call. Values are swapped for a
    # placeholder so the document's own ``;`` or newline cannot split a segment.
    visible = _QUOTED_OR_QUERY_RE.sub(hide, _strip_heredoc_bodies(cmd))
    segments = re.split(r"[;&|\n()`]", visible.replace("\\\n", " "))
    calls = [seg for seg in segments if _GH_GRAPHQL_ANY_RE.search(seg)]
    if not calls:
        return False
    for seg in calls:
        if re.search(r"\s--input\b", seg):
            return False  # the request body comes from there, not from ``query=``
        seg_docs = re.findall(r"\bquery=<doc(\d+)>", seg)
        # Any other ``query=`` (a file, a variable) may be the document that is sent.
        if len(re.findall(r"\bquery=", seg)) != 1 or len(seg_docs) != 1:
            return False
        if int(seg_docs[0]) in expanded:
            return False
        if not _GRAPHQL_READ_RE.match(documents[int(seg_docs[0])]):
            return False
    return True


def cmd_mutation(cmd: str, cwd_scratch: bool = False) -> tuple[str | None, str | None]:
    """Return ``(label, evidence)`` — label in ``{'acting','scratch',None}``.

    ``cwd_scratch`` says the shell already sits in scratch space (Claude Code's
    Bash keeps its cwd between calls; Codex runs each exec in a fresh shell).
    """
    shell = _strip_heredoc_bodies(cmd)
    # ``cat > /dev/null`` discards; the redirect path already skips /dev/
    # targets, so keep the ``cat >`` fileop pattern from reading it as a write.
    unq = _DEVNULL_CAT_RE.sub("cat", _QUOTED_RE.sub("''", shell))
    m = _STRONG_RE.search(unq)
    if m:
        return "acting", unq[max(0, m.start() - 20) : m.end() + 40]
    m = _GH_GRAPHQL_RE.search(unq)
    if m and not _graphql_only_reads(cmd):
        return "acting", unq[max(0, m.start() - 20) : m.end() + 40]
    targets = list(_REDIRECT_RE.findall(unq))
    targets += list(_QUOTED_TARGET_RE.findall(shell))
    for dl in _DOWNLOAD_RE.finditer(cmd):
        t = (dl.group(1) or dl.group(2) or "").strip("'\"")
        if t and not t.startswith("/dev/"):
            targets.append(t)
    sh = _FILEOPS_RE.search(unq)
    py = _PY_WRITE_RE.search(_strip_heredoc_bodies(cmd, keep_python=True))
    fm = sh or py
    in_scratch = bool(_CD_SCRATCH_RE.search(cmd)) or (cwd_scratch and not _CD_ANY_RE.search(cmd))
    if not targets and not fm:
        return None, None
    body = _PRELUDE_RE.sub("", cmd)
    # A fileop whose every named operand is in scratch space is provably
    # scratch-only, even when the shell never ``cd``'d there: ``mkdir -p
    # /tmp/x`` and ``cat > /tmp/x/f.py`` write inside scratch by absolute path.
    # Unknown/relative operands, parent traversal and independent Python writes
    # cannot use the shell-only exemption.
    fileop_operands = _fileop_operands(unq) if sh and not py else None
    scratch_fileop = (
        fileop_operands is not None
        and bool(fileop_operands)
        and all(
            _SCRATCH_PATH_RE.match(o) and o != "/tmp/worktrees" and ".." not in o.split("/")
            for o in fileop_operands
        )
    )
    if sh:
        repo_hit = _ABS_REPO_PATH_RE.search(body) or (
            None if in_scratch else _NONSCRATCH_PATH_RE.search(_PRELUDE_RE.sub("", unq))
        )
    else:
        repo_hit = _ABS_REPO_PATH_RE.search(body)
    if fm and not scratch_fileop and (repo_hit or not in_scratch):
        # Same bias as the redirect path below: outside known scratch space a
        # relative-path fileop (rm foo, mv a b) is counted as acting rather
        # than scratch — a repo-root cwd is the common case. A scratch-only
        # fileop is exempt: absolute repo paths elsewhere in the same line are
        # reads, and the relative-path bias cannot apply to absolute operands.
        evidence_source = unq if sh else cmd
        return "acting", evidence_source[max(0, fm.start() - 20) : fm.end() + 60]
    for t in targets:
        if _SCRATCH_PATH_RE.match(t):
            continue
        if t.startswith("/") or t.startswith("~") or _NONSCRATCH_PATH_RE.search(t):
            return "acting", f"redirect > {t}"
        if not t.startswith("$") and not in_scratch:
            return "acting", f"redirect > {t}"
    evidence_source = unq if sh else cmd
    ev = (
        "fileop " + evidence_source[max(0, fm.start()) : fm.end() + 50]
        if fm
        else f"redirect > {targets[0]}"
    )
    return "scratch", ev


def classify_agent(
    tools: dict[str, int],
    bash_cmds: list[str],
    write_paths: list[str],
    sticky_cwd: bool = True,
) -> tuple[str, list[str]]:
    """Classify a subagent as ``readonly`` / ``scratch`` / ``acting``.

    ``tools`` is accepted for analysis-script compatibility; classification is
    driven by write paths and shell commands (Explore agents can mutate via Bash).
    """
    del tools  # signature compatibility with the analysis script
    label = "readonly"
    ev: list[str] = []
    cwd_scratch = False
    for path in write_paths:
        if _SCRATCH_PATH_RE.match(path) or "/scratchpad/" in path:
            if label == "readonly":
                label = "scratch"
            ev.append(f"write(scratch) {path}")
        else:
            label = "acting"
            ev.append(f"write {path}")
    for cmd in bash_cmds:
        lab, evidence = cmd_mutation(cmd, cwd_scratch)
        if sticky_cwd:
            last_cd = None
            for m in _CD_ANY_RE.finditer(cmd):
                last_cd = m.group(1)
            if last_cd is not None:
                cwd_scratch = bool(_CD_SCRATCH_RE.search("cd " + last_cd))
        if lab == "acting":
            label = "acting"
            ev.append(evidence or cmd[:80])
        elif lab == "scratch" and label == "readonly":
            label = "scratch"
            ev.append(evidence or cmd[:80])
    return label, ev[:6]


def max_concurrency(intervals: list[tuple[float, float]]) -> int:
    """Sweep-line maximum overlap of ``(start, end)`` intervals."""
    events: list[tuple[float, int]] = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((max(end, start), -1))
    # Starts before ends at equal timestamps: a zero-width interval (single
    # record) must count as concurrent with itself (max >= 1), not 0.
    events.sort(key=lambda item: (item[0], -item[1]))
    current = best = 0
    for _, delta in events:
        current += delta
        best = max(best, current)
    return best


def infer_session_kind(
    *,
    harness: str | None,
    entrypoint: str,
    first_prompt: str,
    originator: str = "",
) -> str:
    """Classify interactive vs autonomous from transcript hints (no records join)."""
    for needle, kind in _KIND_RULES:
        if needle in first_prompt:
            return kind
    origin = originator or entrypoint
    if harness in ("claude-code", "claude_code"):
        return "interactive" if entrypoint == "cli" else "oneshot"
    if harness == "codex":
        return "interactive" if origin in ("codex-tui", "codex_interactive") else "oneshot"
    if harness in ("grok", "grok-build"):
        return "autonomous"
    if harness == "gptme":
        return "autonomous" if first_prompt else "unknown"
    if harness == "agy":
        return "interactive" if origin == "agy-native" else "oneshot"
    return "unknown"


# ---------------------------------------------------------------------------
# record scanning
# ---------------------------------------------------------------------------


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _record_ts(record: dict[str, Any]) -> float | None:
    for key in ("timestamp", "created_at", "recorded_at"):
        raw = record.get(key)
        if isinstance(raw, str):
            parsed = _ts(raw)
            if parsed is not None:
                return parsed
    payload = record.get("payload")
    if isinstance(payload, dict):
        raw = payload.get("timestamp")
        if isinstance(raw, str):
            return _ts(raw)
    return None


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(item.get("text") or "")
                elif item.get("type") == "tool_result":
                    parts.append(_text_of(item.get("content")))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def _notif_tag(body: str, key: str) -> str:
    match = _NOTIF_TAGS[key].search(body)
    return (match.group(1) if match else "").strip()


def _collect_notifications(
    text: str, ts: float | None, seen: set[tuple[str, int, int]], dest: list[dict[str, Any]]
) -> None:
    for match in _NOTIF_RE.finditer(text):
        body = match.group(1)
        if not _notif_tag(body, "summary").startswith("Agent"):
            continue
        try:
            dur_ms = int(_notif_tag(body, "duration_ms") or 0)
        except ValueError:
            # duration_ms is a third-party (Claude Code) schema field that may
            # carry arbitrary strings; a malformed value must not abort the scan.
            dur_ms = 0
        key = (
            _notif_tag(body, "task-id"),
            dur_ms,
            len(_notif_tag(body, "result")),
        )
        if key in seen:
            continue
        seen.add(key)
        dest.append(
            {
                "ts": ts,
                "task_id": _notif_tag(body, "task-id"),
                "tool_use_id": _notif_tag(body, "tool-use-id"),
                "text_len": len(body),
                "result_len": len(_notif_tag(body, "result")),
            }
        )


@dataclass
class TranscriptScan:
    """Lightweight scan of one transcript (parent or child)."""

    first_ts: float | None = None
    last_ts: float | None = None
    tools: dict[str, int] = field(default_factory=dict)
    bash_cmds: list[str] = field(default_factory=list)
    write_paths: list[str] = field(default_factory=list)
    agent_calls: list[dict[str, Any]] = field(default_factory=list)
    sendmessages: int = 0
    notifs: list[dict[str, Any]] = field(default_factory=list)
    result_bytes: int = 0
    final_text_len: int = 0
    entrypoint: str = ""
    originator: str = ""
    first_prompt: str = ""
    turn_ts: list[float] = field(default_factory=list)
    spawn_turn_ts: set[float] = field(default_factory=set)
    active_s: float = 0.0
    tokens_total: int = 0


def _bump_active(scan: TranscriptScan, ts: float | None, prev: float | None) -> float | None:
    if ts is None:
        return prev
    if scan.first_ts is None:
        scan.first_ts = ts
    scan.last_ts = ts
    if prev is not None:
        scan.active_s += min(ts - prev, _ACTIVE_GAP_CAP_S)
    return ts


def _scan_cc(records: list[dict[str, Any]]) -> TranscriptScan:
    scan = TranscriptScan()
    prev: float | None = None
    seen_msg: set[str] = set()
    seen_notif: set[tuple[str, int, int]] = set()
    seen_tool_result_ids: set[str] = set()
    for record in records:
        rec_type = record.get("type")
        ts = _record_ts(record)
        if rec_type == "attachment":
            att = record.get("attachment") or {}
            if att.get("type") == "queued_command" and "<task-notification>" in (
                att.get("prompt") or ""
            ):
                _collect_notifications(att.get("prompt") or "", ts, seen_notif, scan.notifs)
            continue
        if rec_type == "session_meta":
            payload = record.get("payload") or {}
            if isinstance(payload, dict) and payload.get("originator"):
                scan.originator = str(payload.get("originator"))
        if rec_type not in ("assistant", "user"):
            continue
        prev = _bump_active(scan, ts, prev)
        if not scan.entrypoint and record.get("entrypoint"):
            scan.entrypoint = str(record.get("entrypoint"))
        msg = record.get("message") or {}
        content = msg.get("content")
        if rec_type == "assistant":
            mid = str(msg.get("id") or record.get("requestId") or record.get("uuid") or "")
            is_new_turn = not mid or mid not in seen_msg
            if mid:
                seen_msg.add(mid)
            if is_new_turn and ts is not None:
                scan.turn_ts.append(ts)
            if isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "text":
                        scan.final_text_len = len(item.get("text") or "")
                    if item.get("type") != "tool_use":
                        continue
                    name = str(item.get("name") or "?")
                    inp = item.get("input") or {}
                    scan.tools[name] = scan.tools.get(name, 0) + 1
                    if name == "Bash":
                        scan.bash_cmds.append(str(inp.get("command") or ""))
                    elif name in _CC_WRITE_TOOLS:
                        scan.write_paths.append(
                            str(inp.get("file_path") or inp.get("notebook_path") or "?")
                        )
                    elif name == "Agent":
                        spawn_ts = ts
                        scan.agent_calls.append(
                            {
                                "id": item.get("id"),
                                "ts": spawn_ts,
                                "type": inp.get("subagent_type") or "default",
                            }
                        )
                        if spawn_ts is not None:
                            scan.spawn_turn_ts.add(spawn_ts)
                    elif name == "SendMessage":
                        scan.sendmessages += 1
        else:
            # A resumed/queued transcript can open with a tool_result payload;
            # that is tool output, not the user's prompt — skip the tool_result
            # blocks but keep any prompt text in the same (mixed) record.
            if not scan.first_prompt:
                if isinstance(content, list):
                    prompt_parts: list[str] = []
                    for item in content:
                        if isinstance(item, dict):
                            if item.get("type") == "text":
                                prompt_parts.append(item.get("text") or "")
                        elif isinstance(item, str):
                            prompt_parts.append(item)
                    prompt_text = "\n".join(prompt_parts)
                else:
                    prompt_text = _text_of(content)
                if prompt_text.strip():
                    scan.first_prompt = prompt_text[:400]
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "tool_result":
                        tid = item.get("tool_use_id") or ""
                        if tid and tid in seen_tool_result_ids:
                            continue
                        if tid:
                            seen_tool_result_ids.add(tid)
                        # Count extracted text, not json.dumps of content-block lists.
                        scan.result_bytes += len(_text_of(item.get("content")))
            text = _text_of(content)
            if "<task-notification>" in text:
                _collect_notifications(text, ts, seen_notif, scan.notifs)
    return scan


def _scan_codex(records: list[dict[str, Any]]) -> TranscriptScan:
    """Best-effort Codex scan for kind/active time and (if present) children."""
    scan = TranscriptScan()
    prev: float | None = None
    for record in records:
        rec_type = record.get("type")
        ts = _record_ts(record)
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if rec_type == "session_meta" and isinstance(payload, dict):
            origin = payload.get("originator")
            if origin:
                scan.originator = str(origin)
            source = payload.get("source")
            if isinstance(source, dict):
                spawn = (source.get("subagent") or {}).get("thread_spawn") or {}
                if spawn.get("parent_thread_id"):
                    scan.agent_calls.append({"id": spawn.get("parent_thread_id"), "ts": ts})
        if ts is not None and rec_type in (
            "session_meta",
            "response_item",
            "event_msg",
            "turn_context",
        ):
            prev = _bump_active(scan, ts, prev)
        if rec_type != "response_item" or not isinstance(payload, dict):
            continue
        ptype = payload.get("type")
        if ptype == "message":
            if payload.get("role") == "assistant" and ts is not None:
                scan.turn_ts.append(ts)
            if payload.get("role") == "user" and not scan.first_prompt:
                scan.first_prompt = _text_of(payload.get("content"))[:400]
        if ptype == "function_call":
            name = str(payload.get("name") or "")
            scan.tools[name] = scan.tools.get(name, 0) + 1
            args = payload.get("arguments")
            parsed: dict[str, Any] = {}
            if isinstance(args, dict):
                parsed = args
            elif isinstance(args, str):
                try:
                    loaded = json.loads(args)
                    if isinstance(loaded, dict):
                        parsed = loaded
                except json.JSONDecodeError:
                    parsed = {}
            if name in ("exec_command", "shell_command", "shell"):
                scan.bash_cmds.append(str(parsed.get("command") or parsed.get("cmd") or ""))
            elif name in ("apply_patch", "write_file"):
                scan.write_paths.append(str(parsed.get("path") or parsed.get("file_path") or "?"))
            elif name == "send_message":
                scan.sendmessages += 1
            elif name == "spawn_agent":
                scan.agent_calls.append({"id": parsed.get("task_name"), "ts": ts})
                if ts is not None:
                    scan.spawn_turn_ts.add(ts)
        if ptype == "agent_message":
            text = _text_of(payload.get("text") or payload.get("content") or "")
            if "FINAL_ANSWER" in text:
                scan.notifs.append(
                    {"ts": ts, "task_id": payload.get("author") or "", "text_len": len(text)}
                )
                scan.final_text_len += len(text)
    return scan


_GPTME_SHELL_LANGS = {"bash", "sh", "shell", "shell-expanded", "ipython"}
_GPTME_WRITE_LANGS = {
    "save",
    "append",
    "patch",
    "insert",
    "replace",
    "touch",
    "mkdir",
    "move",
    "rename",
    "delete",
    "rm",
}


# gptme tools whose ``path`` argument names a file they only read.
_GPTME_READ_TOOLS = {"read", "chats", "vision"}


_IPYTHON_SHELL_MAGIC_RE = re.compile(
    r"^\s*%%(?:(?:bash|sh|system)\b|script\b.*[\s/](?:ba|da|k|z)?sh\b)"
)
_IPYTHON_SHELL_LINE_RE = re.compile(r"^\s*(?:[A-Za-z_]\w*\s*=\s*)?(?:!!?|%(?:sx?|system)\s+)(.+)$")
_IPYTHON_WRITE_MAGIC_RE = re.compile(r"^\s*%%(?:writefile|file)\s+((?:-a\b|--append\b)\s+)?(\S+)")


def _ipython_shell_lines(code: str) -> list[str]:
    """Shell commands an ipython cell runs: ``!cmd``, ``%system`` and ``%%bash`` bodies.

    The cell is passed on as a Python heredoc, whose body is stripped before the
    shell patterns run, so these lines must be handed over on their own.
    """
    lines = code.splitlines()
    if lines and _IPYTHON_SHELL_MAGIC_RE.match(lines[0]):
        return ["\n".join(lines[1:])]
    return [m.group(1) for line in lines if (m := _IPYTHON_SHELL_LINE_RE.match(line))]


def _ipython_write_targets(code: str) -> list[str]:
    """Paths a ``%%writefile``/``%%file`` cell writes; its body is file content."""
    lines = code.splitlines()
    m = _IPYTHON_WRITE_MAGIC_RE.match(lines[0]) if lines else None
    return [m.group(2).strip("'\"")] if m else []


def _scan_gptme(records: list[dict[str, Any]]) -> TranscriptScan:
    """Scan a gptme-format transcript (role + content blocks).

    gptme children write via ``save``/``patch``-style code blocks and mutate via
    shell code blocks, so both feed the classifier — a plain timestamp-only
    scan would classify every writing gptme child as ``readonly``.
    """
    scan = TranscriptScan()
    prev: float | None = None
    for record in records:
        ts = _record_ts(record)
        prev = _bump_active(scan, ts, prev)
        role = record.get("role")
        content = record.get("content")
        if role == "assistant" and ts is not None:
            scan.turn_ts.append(ts)
        if role == "user" and not scan.first_prompt:
            scan.first_prompt = _text_of(content)[:400]
        if isinstance(content, str):
            if role == "assistant":
                for call in message_calls(record, "msg")[0]:
                    scan.tools[call.tool] = scan.tools.get(call.tool, 0) + 1
                    path = call.args.get("path") or call.args.get("file_path")
                    code = call.args.get("code")
                    if call.command:
                        scan.bash_cmds.append(call.command)
                    elif call.tool == "ipython" and code:
                        if _IPYTHON_WRITE_MAGIC_RE.match(str(code)):
                            # This cell saves its body as data; neither Python nor
                            # shell-looking lines in that body are executed.
                            scan.write_paths.extend(_ipython_write_targets(str(code)))
                        else:
                            # Written as the shell command it equals, so cmd_mutation looks
                            # for Python writes and does not read ``x > self.y`` as a redirect.
                            scan.bash_cmds.append(f"python3 - <<'IPYTHON'\n{code}\nIPYTHON")
                            scan.bash_cmds.extend(_ipython_shell_lines(str(code)))
                    if path and call.tool not in _GPTME_READ_TOOLS:
                        scan.write_paths.append(str(path))
            elif role == "system":
                scan.result_bytes += len(content)
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            text = str(block.get("content") or block.get("text") or "")
            if btype == "code":
                lang = str(block.get("lang") or "").lower()
                if lang in _GPTME_WRITE_LANGS:
                    first_line = text.splitlines()[0] if text else "?"
                    scan.write_paths.append(first_line)
                    scan.tools[lang] = scan.tools.get(lang, 0) + 1
                elif lang in _GPTME_SHELL_LANGS:
                    scan.bash_cmds.append(text)
                    scan.tools[lang] = scan.tools.get(lang, 0) + 1
            elif btype == "console":
                scan.result_bytes += len(text)
            elif btype in ("tool_use", "function_call"):
                name = str(block.get("name") or "tool")
                scan.tools[name] = scan.tools.get(name, 0) + 1
                args = block.get("input") or block.get("arguments") or {}
                if isinstance(args, dict):
                    if args.get("command"):
                        scan.bash_cmds.append(str(args["command"]))
                    path = args.get("path") or args.get("file_path")
                    if path and name not in _GPTME_READ_TOOLS:
                        scan.write_paths.append(str(path))
    return scan


def _scan_generic(records: list[dict[str, Any]]) -> TranscriptScan:
    scan = TranscriptScan()
    prev: float | None = None
    for record in records:
        ts = _record_ts(record)
        prev = _bump_active(scan, ts, prev)
        if not scan.first_prompt:
            role = record.get("role")
            if role == "user":
                scan.first_prompt = _text_of(record.get("content"))[:400]
        content = record.get("content")
        if not isinstance(content, list):
            continue
        # Tool-call extraction even for unknown harnesses: without it a child
        # that writes files or runs commands is classified as ``readonly``
        # (labels come from tools/bash_cmds/write_paths), and its tool output
        # bytes are dropped from the summary.
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("tool_use", "function_call"):
                name = str(block.get("name") or "tool")
                scan.tools[name] = scan.tools.get(name, 0) + 1
                args = block.get("input") or block.get("arguments") or {}
                if isinstance(args, dict):
                    if args.get("command"):
                        scan.bash_cmds.append(str(args["command"]))
                    path = args.get("path") or args.get("file_path")
                    if path:
                        scan.write_paths.append(str(path))
            elif btype == "tool_result":
                scan.result_bytes += len(_text_of(block.get("content")))
    return scan


def _scan_agy(records: list[dict[str, Any]]) -> TranscriptScan:
    """Scan an Antigravity CLI (``agy``) trajectory (native step log or wrapper)."""
    from gptme_sessions.agy import (
        AGY_WRITE_TOOLS,
        _unquote_agy_arg,
        extract_agy_child_spawns,
        is_agy_wrapper_meta,
    )

    scan = TranscriptScan()
    prev: float | None = None
    if records and is_agy_wrapper_meta(records[0]):
        scan.originator = "agy-wrapper"
        for record in records:
            ts = _record_ts(record)
            prev = _bump_active(scan, ts, prev)
            rec_type = record.get("type")
            if rec_type == "user" and not scan.first_prompt:
                content = record.get("content")
                if isinstance(content, str) and content.strip():
                    scan.first_prompt = content[:400]
            elif rec_type == "result":
                if ts is not None:
                    scan.turn_ts.append(ts)
                resp = record.get("response")
                if isinstance(resp, str):
                    scan.final_text_len = len(resp)
        return scan

    scan.originator = "agy-native"
    for spawn in extract_agy_child_spawns(records):
        spawn_ts = _ts(spawn.get("spawn_ts"))
        scan.agent_calls.append(
            {
                "id": spawn.get("conversation_id"),
                "ts": spawn_ts,
                "type": spawn.get("agent_type") or "default",
            }
        )
        if spawn_ts is not None:
            scan.spawn_turn_ts.add(spawn_ts)

    for record in records:
        ts = _record_ts(record)
        rec_type = record.get("type")
        if rec_type in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE"):
            prev = _bump_active(scan, ts, prev)
        if rec_type == "USER_INPUT":
            content = record.get("content")
            if not scan.first_prompt and isinstance(content, str) and content.strip():
                scan.first_prompt = content[:400]
        elif rec_type == "PLANNER_RESPONSE":
            if ts is not None:
                scan.turn_ts.append(ts)
            content = record.get("content")
            if isinstance(content, str) and content:
                scan.final_text_len = len(content)
            for call in record.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                name = call.get("name")
                if not isinstance(name, str) or not name:
                    continue
                scan.tools[name] = scan.tools.get(name, 0) + 1
                raw_args = call.get("args")
                args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
                if name == "run_command":
                    cmd = _unquote_agy_arg(args.get("CommandLine"))
                    if cmd:
                        scan.bash_cmds.append(cmd)
                elif name in AGY_WRITE_TOOLS:
                    target = _unquote_agy_arg(args.get("Path"))
                    if target:
                        scan.write_paths.append(target)
                elif name == "send_message":
                    scan.sendmessages += 1
                elif name == "invoke_subagent" or (
                    name == "swarm" and _unquote_agy_arg(args.get("action")) == "add"
                ):
                    if ts is not None:
                        scan.spawn_turn_ts.add(ts)
        elif rec_type == "GENERIC":
            content = record.get("content")
            error = record.get("error")
            text = (
                content
                if isinstance(content, str) and content
                else (error if isinstance(error, str) else "")
            )
            scan.result_bytes += len(text)
    return scan


def scan_records(records: list[dict[str, Any]], harness: str | None) -> TranscriptScan:
    """Scan one transcript according to harness."""
    from gptme_sessions.agy import is_agy_records

    if harness == "codex":
        return _scan_codex(records)
    if harness in ("claude-code", "claude_code"):
        return _scan_cc(records)
    if harness == "gptme":
        return _scan_gptme(records)
    if harness == "agy":
        return _scan_agy(records)
    if harness in ("grok", "grok-build", "pi", "copilot"):
        return _scan_generic(records)
    if is_agy_records(records):
        return _scan_agy(records)
    if any(record.get("type") == "session_meta" for record in records):
        return _scan_codex(records)
    if any(record.get("type") == "assistant" for record in records):
        return _scan_cc(records)
    return _scan_generic(records)


def _child_usage(records: list[dict[str, Any]], harness: str | None) -> dict[str, Any]:
    try:
        from gptme_sessions.agy import extract_usage_agy, is_agy_records
        from .signals import extract_usage_cc, extract_usage_codex, extract_usage_gptme
    except Exception:
        return {}
    usage: dict[str, Any] = {}
    if harness == "agy" or (harness is None and is_agy_records(records)):
        usage = extract_usage_agy(records)
    elif harness in ("claude-code", "claude_code", None):
        if any(r.get("type") == "assistant" for r in records):
            usage = extract_usage_cc(records)
        elif harness == "codex" or any(r.get("type") == "session_meta" for r in records):
            usage = extract_usage_codex(records)
        else:
            usage = extract_usage_gptme(records)
    elif harness == "codex":
        usage = extract_usage_codex(records)
    elif harness == "gptme":
        usage = extract_usage_gptme(records)
    else:
        usage = extract_usage_cc(records) or extract_usage_codex(records)
    return usage


def _child_tokens(records: list[dict[str, Any]], harness: str | None) -> int:
    return int(_child_usage(records, harness).get("total_tokens") or 0)


_USAGE_SPLIT_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_tokens",
    "cache_read_tokens",
    "cache_creation_1h_tokens",
)


def _add_usage_by_model(
    by_model: dict[str, dict[str, int]], usage: dict[str, Any], total_tokens: int
) -> None:
    """Fold one child's usage into the per-model split.

    Children whose extractor reports only ``total_tokens`` (no split) land in
    ``token_count`` so the cost layer can still price them at a blended rate.
    """
    model = str(usage.get("model") or "unknown")
    split = {k: int(usage.get(k) or 0) for k in _USAGE_SPLIT_KEYS}
    if not any(split.values()) and not total_tokens:
        return
    bucket = by_model.setdefault(model, {})
    for key, value in split.items():
        if value:
            bucket[key] = bucket.get(key, 0) + value
    # Blended token_count is only for extractors with no typed split at all.
    # Cache-only children already have cache_* keys; adding total_tokens too
    # would make _price_usage charge both.
    if not any(split.values()) and total_tokens:
        bucket["token_count"] = bucket.get("token_count", 0) + total_tokens


@dataclass
class ChildSpec:
    """One resolved child transcript plus tree metadata."""

    records: list[dict[str, Any]]
    spawn_depth: int = 1
    session_id: str = ""
    tool_use_id: str | None = None
    agent_type: str | None = None
    kind: str = "subagent"
    team_name: str | None = None
    member_name: str | None = None
    tmux_pane_id: str | None = None


def _walk_tree_children(tree: Any) -> list[ChildSpec]:
    out: list[ChildSpec] = []

    def walk(nodes: Iterable[Any]) -> None:
        for node in nodes:
            out.append(
                ChildSpec(
                    records=list(getattr(node, "records", []) or []),
                    spawn_depth=int(getattr(node, "spawn_depth", 1) or 1),
                    session_id=str(getattr(node, "session_id", "") or ""),
                    tool_use_id=getattr(node, "tool_use_id", None),
                    agent_type=getattr(node, "agent_type", None),
                    kind=str(getattr(node, "kind", "subagent") or "subagent"),
                    team_name=getattr(node, "team_name", None),
                    member_name=getattr(node, "member_name", None),
                    tmux_pane_id=getattr(node, "tmux_pane_id", None),
                )
            )
            walk(getattr(node, "children", []) or [])

    walk(getattr(tree, "subagents", []) or [])
    return out


def summarize_subagents(
    parent_records: list[dict[str, Any]],
    children: list[ChildSpec],
    *,
    harness: str | None = None,
) -> dict[str, Any]:
    """Compute ``subagent_summary`` from parent records and resolved children."""
    parent = scan_records(parent_records, harness)
    summary = empty_summary()
    summary["session_kind"] = infer_session_kind(
        harness=harness,
        entrypoint=parent.entrypoint,
        first_prompt=parent.first_prompt,
        originator=parent.originator,
    )
    summary["active_seconds"] = int(round(parent.active_s))
    summary["subagent_resumes"] = parent.sendmessages
    summary["spawns_total"] = sum(1 for child in children if child.spawn_depth <= 1)
    if not children:
        return summary

    labels: Counter[str] = Counter()
    intervals: list[tuple[float, float]] = []
    depth_max = 0
    tokens_total = 0
    usage_by_model: dict[str, dict[str, int]] = {}
    seconds_total = 0
    tool_output_bytes = 0
    child_done_ts: dict[str, float] = {}
    # Per-child rows, aligned with `children` by index — populated here with
    # everything the first pass already computes, then annotated with
    # `result_used` in the kept-working pass below (top-level children only;
    # nested (depth>1) children keep `result_used=None` — not computed).
    child_rows: list[dict[str, Any]] = []

    sticky = harness in ("claude-code", "claude_code", None)
    for child in children:
        depth_max = max(depth_max, child.spawn_depth)
        scanned = scan_records(child.records, harness)
        label, _ = classify_agent(
            scanned.tools, scanned.bash_cmds, scanned.write_paths, sticky_cwd=sticky
        )
        labels[label] += 1
        child_tokens = 0
        try:
            child_usage = _child_usage(child.records, harness)
            child_tokens = int(child_usage.get("total_tokens") or 0)
            tokens_total += child_tokens
            _add_usage_by_model(usage_by_model, child_usage, child_tokens)
        except Exception:
            # Best-effort per child: one malformed child's usage extraction
            # must not abort the whole summary (the caller wraps the entire
            # summarize_subagents call, so an unguarded raise would replace
            # every computed field with empty_summary).
            pass
        duration_s = 0
        if scanned.first_ts is not None and scanned.last_ts is not None:
            intervals.append((scanned.first_ts, scanned.last_ts))
            duration_s = int(round(scanned.last_ts - scanned.first_ts))
            seconds_total += duration_s
            agent_id = child.session_id.removeprefix("agent-")
            child_done_ts[agent_id] = scanned.last_ts
            if child.tool_use_id:
                child_done_ts[str(child.tool_use_id)] = scanned.last_ts
        tool_output_bytes += scanned.result_bytes
        row: dict[str, Any] = {
            "agent_type": child.agent_type or "default",
            "kind": child.kind or "subagent",
            "label": label,
            "spawn_depth": child.spawn_depth,
            "duration_s": duration_s,
            "tokens": child_tokens,
            "tool_output_bytes": scanned.result_bytes,
            "result_used": None,
        }
        if child.team_name:
            row["team_name"] = child.team_name
        if child.member_name:
            row["member_name"] = child.member_name
        if child.tmux_pane_id:
            row["tmux_pane_id"] = child.tmux_pane_id
        child_rows.append(row)

    summary["subagents_total"] = len(children)
    summary["teammates_total"] = sum(1 for child in children if child.kind == "teammate")
    summary["subagents_depth_max"] = depth_max
    summary["subagents_max_concurrent"] = max_concurrency(intervals)
    summary["subagents_readonly"] = int(labels.get("readonly", 0))
    summary["subagents_scratch"] = int(labels.get("scratch", 0))
    summary["subagents_acting"] = int(labels.get("acting", 0))
    summary["subagent_tokens_total"] = tokens_total
    summary["subagent_usage_by_model"] = usage_by_model
    summary["subagent_seconds_total"] = seconds_total
    summary["subagent_tool_output_bytes"] = tool_output_bytes
    summary["subagent_report_bytes"] = sum(int(n.get("text_len") or 0) for n in parent.notifs)

    notif_by_id: dict[str, float] = {}
    for notif in parent.notifs:
        for key in (notif.get("task_id"), notif.get("tool_use_id")):
            if key and key not in notif_by_id and notif.get("ts"):
                notif_by_id[str(key)] = float(notif["ts"])
    # Whether this harness writes <task-notification> blocks at all. Only then
    # is a missing notification evidence of non-consumption (see result_used).
    notifications_supported = bool(parent.notifs)

    # Parent-side launch timestamps (from the Agent tool call) are the correct
    # kept-working window start: a non-spawn parent turn between the launch and
    # the child's first emitted record would otherwise be excluded.
    # Keyed match covers metadata toolUseId. Greedy fallback covers Agent
    # calls with no id and children whose metadata is missing — both used
    # to silently start the window at the child's first record.
    launches: list[tuple[float, str | None]] = []
    spawn_ts_by_id: dict[str, float] = {}
    for call in parent.agent_calls:
        call_ts = call.get("ts")
        if call_ts is None:
            continue
        ts = float(call_ts)
        raw_id = call.get("id")
        cid = str(raw_id) if raw_id else None
        launches.append((ts, cid))
        if cid:
            spawn_ts_by_id.setdefault(cid, ts)

    # Resolve launch timestamps in two deterministic passes instead of the
    # children list's (filename) order. Filename order does not represent
    # launch order, and the claimed-launch bookkeeping makes a single greedy
    # pass order-dependent: when both the Agent calls and the children lack
    # ids, whichever child is listed first claims the eligible launch and the
    # rest fall back to their own first record — assigning the wrong window
    # start and mis-counting spawns_parent_kept_working.
    top_children = [(i, c) for i, c in enumerate(children) if c.spawn_depth <= 1]
    scan_bounds: dict[int, tuple[float | None, float | None]] = {}
    for i, child in top_children:
        scanned = scan_records(child.records, harness)
        scan_bounds[i] = (scanned.first_ts, scanned.last_ts)

    spawn_ts_by_child: dict[int, float | None] = {}
    claimed_launches: set[int] = set()
    unmatched: list[tuple[int, ChildSpec]] = []
    # Pass 1: a child whose metadata carries an id claims that launch.
    for i, child in top_children:
        agent_id = child.session_id.removeprefix("agent-")
        matched_ts: float | None = None
        for key in (child.tool_use_id, agent_id, child.session_id):
            if not key:
                continue
            id_ts = spawn_ts_by_id.get(str(key))
            if id_ts is None:
                continue
            for j, (lts, lid) in enumerate(launches):
                if j not in claimed_launches and lid == str(key) and lts == id_ts:
                    claimed_launches.add(j)
                    break
            matched_ts = id_ts
            break
        if matched_ts is None:
            unmatched.append((i, child))
        else:
            spawn_ts_by_child[i] = matched_ts
    # Pass 2: remaining children take the latest unclaimed launch at or before
    # their first record, in ascending first-record order (a stable,
    # order-independent chronological assignment).
    for i, _child in sorted(
        unmatched,
        key=lambda item: (
            scan_bounds[item[0]][0] is None,
            scan_bounds[item[0]][0] or 0.0,
        ),
    ):
        first_ts = scan_bounds[i][0]
        best_j: int | None = None
        best_ts: float | None = None
        for j, (lts, _lid) in enumerate(launches):
            if j in claimed_launches:
                continue
            if first_ts is None or lts <= first_ts:
                if best_ts is None or lts >= best_ts:
                    best_ts = lts
                    best_j = j
        if best_j is not None and best_ts is not None:
            claimed_launches.add(best_j)
            spawn_ts_by_child[i] = best_ts
        else:
            spawn_ts_by_child[i] = first_ts

    kept = 0
    for i, child in top_children:
        agent_id = child.session_id.removeprefix("agent-")
        t_spawn = spawn_ts_by_child[i]
        # The child's last emitted record is its actual completion time; the
        # task-notification is delivered to the parent later, so preferring
        # notif_by_id here would extend the kept-working window past the
        # child's finish and over-count parent turns as kept-working.
        t_done = (
            child_done_ts.get(agent_id)
            or scan_bounds[i][1]
            or notif_by_id.get(agent_id)
            or (notif_by_id.get(str(child.tool_use_id)) if child.tool_use_id else None)
        )
        if t_spawn is None or t_done is None:
            continue
        parent_turns = sum(
            1
            for turn in parent.turn_ts
            if t_spawn < turn < t_done and turn not in parent.spawn_turn_ts
        )
        if parent_turns >= 1:
            kept += 1
        # result_used: notification received in the parent's trajectory is the
        # strongest available signal that the child's result was delivered and
        # available for consumption.  "Parent was busy while child ran"
        # (parent_turns >= 1) is kept-working, not result consumption.
        #
        # A missing notification is only evidence of non-consumption when the
        # harness emits notifications at all. gptme, codex and grok never write
        # <task-notification> blocks, so without this guard every child there
        # would be marked False — and the judge rubric treats False as evidence
        # of waste, mislabelling all delegation in those harnesses. Absence of a
        # signal is not a signal of absence, so report None (unknown) instead.
        if notifications_supported:
            notif_ts_for_child = (
                notif_by_id.get(agent_id)
                or notif_by_id.get(child.session_id)
                or (notif_by_id.get(str(child.tool_use_id)) if child.tool_use_id else None)
            )
            child_rows[i]["result_used"] = notif_ts_for_child is not None
    summary["spawns_parent_kept_working"] = kept
    # Only expose top-level (depth <= 1) children in the breakdown — nested
    # descendants would inflate the row count and corrupt the delegation signal.
    summary["subagent_children"] = [child_rows[i] for i, _ in top_children]

    idle_max = 0.0
    if intervals and len(parent.turn_ts) > 1:
        for start, end in zip(parent.turn_ts, parent.turn_ts[1:]):
            gap = end - start
            if gap > idle_max and any(a <= start and end <= b + 5 for a, b in intervals):
                idle_max = gap
    summary["parent_idle_max_seconds"] = int(round(idle_max)) if intervals else 0
    return summary


def summarize_session_tree(tree: Any) -> dict[str, Any]:
    """Compute ``subagent_summary`` from a :class:`SessionTree`."""
    harness = getattr(getattr(tree, "parent", None), "harness", None)
    return summarize_subagents(
        list(getattr(tree, "parent_records", []) or []),
        _walk_tree_children(tree),
        harness=harness,
    )
