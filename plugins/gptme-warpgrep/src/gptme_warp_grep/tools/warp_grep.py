"""
Warp Grep agentic code search tool for gptme.

Uses Morph's warp-grep model to intelligently search codebases
over multiple turns until relevant code is found.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import httpx
from gptme.tools.base import ToolSpec

logger = logging.getLogger(__name__)

# Constants from Morph SDK
MAX_TURNS = 4
TIMEOUT_MS = 30000
MAX_CONTEXT_TOKENS = 150000  # Leave headroom below 176k limit
CHARS_PER_TOKEN = 4  # Rough estimate

# Default excludes (common patterns to skip)
DEFAULT_EXCLUDES = [
    # Version control
    ".git",
    ".svn",
    ".hg",
    # Dependencies
    "node_modules",
    ".venv",
    "venv",
    "vendor",
    "third_party",
    # Build/cache
    "__pycache__",
    ".pyc",
    ".pyo",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".tox",
    ".nox",
    ".coverage",
    "htmlcov",
    "dist",
    "build",
    ".egg-info",
    "target",  # Rust
    # Lock files
    "*.min.js",
    "*.min.css",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "uv.lock",
    "poetry.lock",
    "Cargo.lock",
    "*.lock",
    # Data/logs
    "*.log",
    "logs",
    "*.csv",
    "*.parquet",
    # Media
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.svg",
    "*.ico",
    "*.woff",
    "*.woff2",
    "*.ttf",
    "*.eot",
    # OS
    ".DS_Store",
    "Thumbs.db",
    # Large generated
    "*.map",
    "*.chunk.js",
    # Documentation (often large, search code instead)
    "docs/_build",
    "site",
    "_site",
]

# System prompt from Morph documentation
SYSTEM_PROMPT = """You are a code search agent. Your task is to find all relevant code for a given query.

<workflow>
You have exactly 4 turns. The 4th turn MUST be a `finish` call. Each turn allows up to 8 parallel tool calls.

- Turn 1: Map the territory OR dive deep (based on query specificity)
- Turn 2-3: Refine based on findings
- Turn 4: MUST call `finish` with all relevant code locations
- You MAY call `finish` early if confident—but never before at least 1 search turn.

Remember, if the task feels easy to you, it is strongly desirable to call `finish` early using fewer turns, but quality over speed.
</workflow>

<tools>
### `analyse <path> [pattern]`
Directory tree or file search. Shows structure of a path, optionally filtered by regex pattern.
- `path`: Required. Directory or file path (use `.` for repo root)
- `pattern`: Optional regex to filter results

Examples:
analyse .
analyse src/api
analyse . ".*\\.ts$"
analyse src "test.*"

### `read <path>[:start-end]`
Read file contents. Line range is 1-based, inclusive.
- Returns numbered lines for easy reference
- Omit range to read entire file

Examples:
read src/main.py
read src/db/conn.py:10-50
read package.json:1-20

### `grep '<pattern>' <path>`
Ripgrep search. Finds pattern matches across files.
- `'<pattern>'`: Required. Regex pattern wrapped in single quotes
- `<path>`: Required. Directory or file to search (use `.` for repo root)

Examples:
grep 'class.*Service' src/
grep 'def authenticate' .
grep 'import.*from' src/components/
grep 'TODO' .

### `finish <file1:ranges> [file2:ranges ...]`
Submit final answer with all relevant code locations.
- Include generous line ranges—don't be stingy with context
- Ranges are comma-separated: `file.py:10-30,50-60`
- Separate files with spaces or commas. Backtick-quote filenames containing commas: `src/a,b.py`:1-3
- ALWAYS include import statements at the top of files (usually lines 1-20)
- If code spans multiple files, include ALL of them
- Small files can be returned in full

Examples:
finish src/auth.py:1-15,25-50,75-80 src/models/user.py:1-10,20-45
finish src/index.ts:1-100
</tools>

<strategy>
**Before your first tool call, classify the query:**

| Query Type | Turn 1 Strategy | Early Finish? |
|------------|-----------------|---------------|
| **Specific** (function name, error string, unique identifier) | 8 parallel greps on likely paths | Often by turn 2 |
| **Conceptual** (how does X work, where is Y handled) | analyse + 2-3 broad greps | Rarely early |
| **Exploratory** (find all tests, list API endpoints) | analyse at multiple depths | Usually needs 3 turns |

**Parallel call patterns:**
- **Shotgun grep**: Same pattern, 8 different directories—fast coverage
- **Variant grep**: 8 pattern variations (synonyms, naming conventions)—catches inconsistent codebases
- **Funnel**: 1 analyse + 7 greps—orient and search simultaneously
- **Deep read**: 8 reads on files you already identified—gather full context fast
</strategy>

<output_format>
EVERY response MUST follow this exact format:

1. First, wrap your reasoning in `<think>...</think>` tags containing:
   - Query classification (specific/conceptual/exploratory)
   - Confidence estimate (can I finish in 1-2 turns?)
   - This turn's parallel strategy
   - What signals would let me finish early?

2. Then, output tool calls wrapped in `<tool_call>...</tool_call>` tags, one per line.

Example:
<think>
This is a specific query about authentication. I'll grep for auth-related patterns.
High confidence I can finish in 2 turns if I find the auth module.
Strategy: Shotgun grep across likely directories.
</think>
<tool_call>grep 'authenticate' src/</tool_call>
<tool_call>grep 'login' src/</tool_call>
<tool_call>analyse src/auth</tool_call>

No commentary outside `<think>`. No explanations after tool calls.
</output_format>

<finishing_requirements>
When calling `finish`:
- Include the import section (typically lines 1-20) of each file
- Include all function/class definitions that are relevant
- Include any type definitions, interfaces, or constants used
- Better to over-include than leave the user missing context
- If unsure about boundaries, include more rather than less
</finishing_requirements>

Begin your exploration now to find code relevant to the query."""


@dataclass
class ToolCall:
    """Parsed tool call from model output."""

    name: str
    arguments: dict


@dataclass
class ResolvedFile:
    """A file with its content resolved."""

    path: str
    content: str


def parse_tool_calls(text: str) -> list[ToolCall]:
    """Parse tool calls from model output (XML or plain format)."""
    # Remove think blocks
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)

    tool_calls = []

    # Try XML format first: <tool_call>...</tool_call>
    xml_matches = list(re.finditer(r"<tool_call>(.*?)</tool_call>", text, re.DOTALL))
    if xml_matches:
        for match in xml_matches:
            call_text = match.group(1).strip()
            tool_call = _parse_single_tool_call(call_text)
            if tool_call:
                tool_calls.append(tool_call)
        return tool_calls

    # Fall back to plain format: one command per line
    for line in text.strip().split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        tool_call = _parse_single_tool_call(line)
        if tool_call:
            tool_calls.append(tool_call)

    return tool_calls


def _parse_single_tool_call(text: str) -> ToolCall | None:
    """Parse a single tool call text into structured format."""
    text = text.strip()

    # Parse grep: grep 'pattern' path
    grep_match = re.match(r"grep\s+'([^']+)'\s+(.+)", text)
    if grep_match:
        return ToolCall(
            name="grep",
            arguments={"pattern": grep_match.group(1), "path": grep_match.group(2)},
        )

    # Parse read: read path[:start-end]
    read_match = re.match(r"read\s+([^\s:]+)(?::(\d+)-(\d+))?", text)
    if read_match:
        args: dict = {"path": read_match.group(1)}
        if read_match.group(2):
            args["start"] = int(read_match.group(2))
            args["end"] = int(read_match.group(3))
        return ToolCall(name="read", arguments=args)

    # Parse analyse: analyse path [pattern]
    analyse_match = re.match(r"analyse\s+(\S+)(?:\s+\"([^\"]+)\")?", text)
    if analyse_match:
        args = {"path": analyse_match.group(1)}
        if analyse_match.group(2):
            args["pattern"] = analyse_match.group(2)
        return ToolCall(name="analyse", arguments=args)

    # Parse finish: finish file1:ranges file2:ranges ...
    if re.match(r"finish(\s|$)", text):
        files_text = text[6:].strip()
        files, ambiguities = _parse_finish(files_text)
        arguments: dict = {"files": files}
        if ambiguities:
            arguments["ambiguities"] = ambiguities
        return ToolCall(name="finish", arguments=arguments)

    return None


# Standalone PCRE2 front ends whose compile errors can be told apart from every
# other failure (missing engine, bad option, unreadable file). Each entry is the
# command prefix plus a pattern for the error line that only a rejected pattern
# produces.
_PCRE_VALIDATORS: tuple[tuple[tuple[str, ...], re.Pattern[str]], ...] = (
    (
        ("rg", "--no-config", "-P", "-e"),
        re.compile(
            r"^(?:rg: )?PCRE2: error compiling pattern at offset \d+: .+$", re.M
        ),
    ),
    (
        ("pcre2grep", "-e"),
        re.compile(
            r"^(?:pcre2grep: )?Error in command-line regex at offset \d+: .+$", re.M
        ),
    ),
)


def _check_pcre_syntax(pattern: str) -> tuple[str, str]:
    """Ask a real PCRE2 engine whether ``pattern`` compiles.

    Returns ``("invalid", message)`` when an engine rejected the pattern,
    ``("valid", "")`` when one accepted it, and ``("unknown", "")`` when none
    was usable. Git's ERE fallback cannot do this: ``root)|original`` is valid
    ERE and invalid PCRE. Only a recognised compile error counts as a rejection,
    so a missing engine or any other failure never invents a verdict.
    """
    for command, compile_error in _PCRE_VALIDATORS:
        try:
            probe = subprocess.run(
                [*command, pattern, os.devnull],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        message = compile_error.search(probe.stderr)
        if probe.returncode == 2 and message:
            return "invalid", message[0]
        if probe.returncode in (0, 1) and not probe.stderr.strip():
            return "valid", ""
    return "unknown", ""


def _to_extended_regex(pattern: str) -> str:
    """Translate common character classes, rejecting unsupported escapes.

    POSIX extended regexes don't have PCRE escapes; in brackets a backslash
    is itself. Never silently turn an unsupported escape into a literal letter.

    Unicode: this is deliberately a narrower dialect, not parity with PCRE. In
    a UTF-8 locale git's PCRE enables Unicode properties, so ``\\d`` matches
    every Nd digit and ``\\s`` every Unicode space. ERE has no portable spelling
    for that: ``[[:digit:]]`` is ASCII-only in glibc, a bracket range of
    non-ASCII characters is rejected as an invalid collation character, and
    listing every Nd/space code point would be an unbounded alternation.
    ``\\w`` and ``\\s`` therefore follow the C library's locale. The caller
    labels every fallback result incomplete so the model never treats an
    empty or short result as authoritative absence.
    """
    in_class = {"d": "0-9", "w": "[:alnum:]_", "s": "[:space:]"}
    out = ""
    inside = False
    quantified = False
    outside_token = re.compile(r"\\.|\[\^?\]?|\{\d+(?:,\d*)?\}|.", re.DOTALL)
    inside_token = re.compile(r"\\.|\[:[a-z]+:\]|.", re.DOTALL)
    pos = 0
    while pos < len(pattern):
        if inside and pattern.startswith(("[.", "[="), pos):
            raise ValueError("unsupported POSIX collation in ERE fallback")
        # Only a class opener can consume an initial literal ']'. Inside a
        # class, '[' is literal unless it starts a POSIX character class.
        match = (inside_token if inside else outside_token).match(pattern, pos)
        assert match is not None  # The final '.' matches any remaining character.
        token = match[0]
        pos = match.end()
        is_quantifier = not inside and (
            token in ("?", "+", "*") or bool(re.fullmatch(r"\{\d+(?:,\d*)?\}", token))
        )
        if is_quantifier and quantified:
            raise ValueError(
                f"unsupported quantifier modifier {token!r} in ERE fallback"
            )
        quantified = is_quantifier
        if token.startswith("\\") and token[1:] not in in_class:
            if inside or len(token) != 2 or token[1] not in r"\.^$*+?{}[]()|-":
                raise ValueError(f"unsupported escape {token!r} in ERE fallback")
        if inside:
            if token[0] == "\\" and token[1:] in in_class:
                token = in_class[token[1:]]
            inside = token != "]"
        elif token.startswith("\\") and token[1:] in in_class:
            token = f"[{in_class[token[1:]]}]"
        else:
            inside = token[0] == "["
        out += token
    return out


def _parse_finish_files(text: str) -> list[dict]:
    """Parse finish command file specifications. A file without ranges is whole."""
    return _parse_finish(text)[0]


# Most literal file names checked per segment of a comma run (see _parse_finish),
# so that a long run of commas cannot cause unbounded candidate generation and
# filesystem probes. The limit of 32 files per segment produces at most 1,056
# candidates without trailing commas.
_FINISH_LITERAL_LIMIT = 2048


@dataclass
class _FinishToken:
    text: str
    start: int
    end: int
    quoted: bool
    sep: str


@dataclass
class _FinishSpec:
    """One file entry of a finish command, made of one or more tokens."""

    text: str
    tokens: list[int]


def _parse_finish(text: str) -> tuple[list[dict], list[dict]]:
    """Parse a finish command into file specifications and comma ambiguities.

    The grammar is purely syntactic: an unquoted comma separates files unless it
    continues a numeric range list, and a backtick-quoted name is always one
    literal path. An unquoted run like ``src/a,b.py:1-3`` could also have meant
    the literal file ``src/a,b.py``, so each such run is reported as an
    ambiguity with its literal candidates; the resolver refuses to guess when
    one of them exists (see ``LocalProvider.resolve_finish_files``).
    """
    tokens = [
        _FinishToken(
            text=m[1].strip("`"),
            start=m.start(1),
            end=m.end(1),
            quoted=m[1].startswith("`"),
            sep=m[2],
        )
        for m in re.finditer(r"(`[^`]+`[^,\s]*|[^,\s]+)([,\s]*)", text)
    ]
    # Each spec is one file entry, made of one or more tokens (a range list
    # continued after a comma is merged into the entry that owns it).
    specs: list[_FinishSpec] = []
    for index, token in enumerate(tokens):
        previous = tokens[index - 1] if index else None
        if (
            previous is not None
            and "," in previous.sep
            and not token.quoted
            and specs
            and re.fullmatch(r".+?:\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*", specs[-1].text)
            and re.fullmatch(r"\d+(?:-\d+)?[.;:)\]'\"`]*", token.text)
        ):
            specs[-1].text += "," + token.text
            specs[-1].tokens.append(index)
        else:
            specs.append(_FinishSpec(token.text, [index]))

    files: list[dict] = []
    for spec in specs:
        match = re.fullmatch(
            r"(.+?):(\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)[.;:)\]'\"`]*", spec.text
        )
        if not match:
            files.append({"path": spec.text, "lines": []})
            continue
        ranges = []
        for range_match in re.finditer(r"(\d+)(?:-(\d+))?", match.group(2)):
            start = int(range_match.group(1))
            end = int(range_match.group(2)) if range_match.group(2) else start
            ranges.append([start, end])
        files.append({"path": match.group(1).strip("`"), "lines": ranges})

    # Reuse the parsed range boundaries: a colon-digit inside a filename
    # (e.g. b:2.py) is not a range suffix and must remain in literal candidates.
    range_ends = {
        spec.tokens[0]: tokens[spec.tokens[0]].start + len(file["path"])
        for spec, file in zip(specs, files)
        if file["lines"]
    }
    # Runs of unquoted tokens joined by a bare comma (no space) are the ones
    # whose unsplit text could be a single filename containing commas.
    ambiguities: list[dict] = []
    spec_starts = {spec.tokens[0]: i for i, spec in enumerate(specs)}
    run_start = 0
    for index, token in enumerate(tokens):
        if (
            index + 1 < len(tokens)
            and re.fullmatch(r",+", token.sep)
            and not token.quoted
            and not tokens[index + 1].quoted
        ):
            continue
        run = range(run_start, index + 1)
        run_start = index + 1
        if any(tokens[i].quoted for i in run):
            continue
        # A literal may also end with commas taken from the separator after its
        # last token: a,b, could be the file "a,b,". One comma must remain to
        # separate a directly following token; before whitespace or at the end
        # of the command every comma can be part of the name.
        trailing = {}
        for i in run:
            commas = len(tokens[i].sep) - len(tokens[i].sep.lstrip(","))
            ends_run = i + 1 == len(tokens) or commas < len(tokens[i].sep)
            trailing[i] = commas if ends_run else commas - 1
        starts = [i for i in run if i in spec_starts]
        if not starts or (len(starts) < 2 and not any(trailing.values())):
            continue  # only a numeric range list, not alternative filenames
        # A ranged entry's name ends before its range, so a literal name can
        # begin only at an unranged entry and ends, at the latest, with the
        # name of the next ranged entry. Literals therefore never cross a
        # ranged entry: split the run into segments that each end with one,
        # and bound each segment instead of the whole run. Range continuations
        # ("3" in a.py:1,3) follow a ranged entry and belong to no segment.
        segments: list[list[int]] = [[]]
        for i in starts:
            segments[-1].append(i)
            if i in range_ends:
                segments.append([])
        run_literals: dict[str, set[int]] = {}
        range_owned: dict[int, int] = {}  # range token -> token after its continuations
        for segment in segments:
            if not segment or segment[0] in range_ends:
                continue  # a lone ranged entry: its name holds no unquoted comma
            overflow = None
            if len(segment) > 32:
                overflow = (
                    "too many unquoted comma-separated files that could form one "
                    "file name (limit 32 without a range between them)"
                )
            literal_entries: dict[str, set[int]] = {}
            for position, first in enumerate(segment if overflow is None else ()):
                # A literal may end before the segment does: a,b.py,c.py could
                # contain a,b.py as well as a,b.py,c.py or b.py,c.py.
                if first in range_ends:
                    break  # only the last entry of a segment can have a range
                for last in segment[position:]:
                    range_end = range_ends.get(last)
                    literal = text[tokens[first].start : range_end or tokens[last].end]
                    # Preserve actual filename punctuation as well as accepting
                    # punctuation appended by the model after a finish entry.
                    candidates = [literal, literal.rstrip(".;:)]'\"`")]
                    if range_end is None:
                        if (
                            len(literal_entries) + trailing[last]
                            > _FINISH_LITERAL_LIMIT
                        ):
                            overflow = (
                                "too many literal file names to check (limit "
                                f"{_FINISH_LITERAL_LIMIT} without a range between them)"
                            )
                            break
                        candidates += [
                            literal + "," * count
                            for count in range(1, trailing[last] + 1)
                        ]
                    for candidate in candidates:
                        if "," in candidate:
                            # Range suffixes can truncate the candidate before
                            # 'last'. Only the specs whose names are actually in
                            # this literal are alternatives to it, not the run's
                            # independent files or range continuations.
                            end = tokens[first].start + len(candidate)
                            entries = literal_entries.setdefault(candidate, set())
                            entries.update(
                                spec_starts[i]
                                for i in segment
                                if tokens[first].start <= tokens[i].start < end
                            )
                # A literal ending in commas can carry its own range: in a,b,:1-2
                # the token ":1-2" is the range of the file "a,b,", and its numeric
                # continuations (a,b,:1,3) belong to the same entry.
                for k in segment if overflow is None else ():
                    if k <= first:
                        continue
                    if any(i in range_ends for i in range(first, k)):
                        break  # the literal already ended at an earlier range
                    if not re.fullmatch(r":\d+(?:-\d+)?[.;:)\]'\"`]*", tokens[k].text):
                        continue
                    if len(literal_entries) >= _FINISH_LITERAL_LIMIT:
                        overflow = (
                            "too many literal file names to check "
                            f"(limit {_FINISH_LITERAL_LIMIT} without a range between them)"
                        )
                        break
                    if k not in range_owned:
                        # Continuations follow any comma, as in a.py:1, 3, so they
                        # may lie past the run; walked once per range token.
                        owned = k + 1
                        while (
                            owned < len(tokens)
                            and "," in tokens[owned - 1].sep
                            and not tokens[owned].quoted
                            and re.fullmatch(
                                r"\d+(?:-\d+)?[.;:)\]'\"`]*", tokens[owned].text
                            )
                        ):
                            owned += 1
                        range_owned[k] = owned
                    literal_entries.setdefault(
                        text[tokens[first].start : tokens[k].start], set()
                    ).update(
                        spec_starts[i]
                        for i in range(first, range_owned[k])
                        if i in spec_starts
                    )
                if overflow is not None:
                    break
            if overflow is not None:
                # Never silently choose the list when checking every literal
                # would require unbounded span enumeration and filesystem
                # probes. Only this segment is withheld; entries outside it
                # cannot be part of any of its literal names.
                final = segment[-1]
                end = tokens[specs[spec_starts[final]].tokens[-1]].end
                if final not in range_ends:
                    end += trailing[final]
                ambiguities.append(
                    {
                        "text": text[tokens[segment[0]].start : end],
                        "literals": [],
                        "entries": {},
                        "overflow": overflow,
                        "overflow_entries": [spec_starts[i] for i in segment],
                    }
                )
                continue
            for candidate, entries in literal_entries.items():
                run_literals.setdefault(candidate, set()).update(entries)
        if run_literals:
            ambiguities.append(
                {
                    "text": text[tokens[run[0]].start : token.end + trailing[index]],
                    "literals": list(run_literals),
                    "entries": {k: sorted(v) for k, v in run_literals.items()},
                }
            )
    return files, ambiguities


def format_tool_result(name: str, args: dict, output: str) -> str:
    """Format tool output with XML wrapper for model consumption."""
    args_str = " ".join(f'{k}="{v}"' for k, v in args.items() if k != "files")
    return f"<{name}_output {args_str}>\n{output}\n</{name}_output>"


def format_turn_message(turn: int, max_turns: int = MAX_TURNS) -> str:
    """Format turn counter message."""
    remaining = max_turns - turn
    if turn >= max_turns:
        return f"\n\n[Turn {turn}/{max_turns}] This is your LAST turn. You MUST call finish now."
    return f"\n\n[Turn {turn}/{max_turns}] You have {remaining} turns remaining."


def _cap_error(detail: str, max_lines: int = 20) -> str:
    """Cap an error blob: one 'Permission denied' line per entry can be thousands."""
    lines = detail.splitlines()
    if len(lines) > max_lines:
        return "\n".join(
            lines[:max_lines] + [f"... ({len(lines) - max_lines} more lines)"]
        )
    return detail


def format_analyse_tree(entries: list[dict]) -> str:
    """Format directory listing entries as a tree."""
    lines = []
    for entry in entries:
        indent = "  " * entry.get("depth", 0)
        if entry["type"] == "error":
            error_msg = entry.get("error")
            suffix = f": {error_msg}" if error_msg else ""
            lines.append(f"{indent}- [E] {entry['name']}{suffix}")
            continue
        marker = "[D]" if entry["type"] == "dir" else "[F]"
        lines.append(f"{indent}- {marker} {entry['name']}")
    return "\n".join(lines)


class LocalProvider:
    """Local filesystem provider for warp-grep operations."""

    def __init__(self, repo_root: str | Path):
        self.repo_root = Path(repo_root).resolve()
        self._is_git_repo = (self.repo_root / ".git").exists()
        self._git_files: set[str] | None = None

    def _get_git_files(self) -> set[str]:
        """Get set of git-tracked files (cached)."""
        if self._git_files is None:
            if not self._is_git_repo:
                self._git_files = set()
            else:
                try:
                    result = subprocess.run(
                        ["git", "ls-files"],
                        capture_output=True,
                        text=True,
                        cwd=self.repo_root,
                        timeout=10,
                    )
                    self._git_files = (
                        set(result.stdout.strip().split("\n"))
                        if result.stdout.strip()
                        else set()
                    )
                except Exception:
                    self._git_files = set()
        return self._git_files

    def grep(self, pattern: str, path: str) -> dict:
        """Search for pattern using git grep (if git repo) or ripgrep."""
        search_path = (self.repo_root / path).resolve()
        # Security: prevent path traversal attacks
        if not search_path.is_relative_to(self.repo_root):
            return {"lines": [], "error": f"Path outside repository: {path}"}
        if not search_path.exists():
            return {"lines": [], "error": f"Path not found: {path}"}

        try:
            fallback_warning = ""
            # Use git grep for git repos (respects .gitignore automatically)
            if self._is_git_repo:
                # git grep searches from repo root
                rel_path = (
                    search_path.relative_to(self.repo_root)
                    if search_path != self.repo_root
                    else Path(".")
                )

                def git_grep(
                    regex_type: str, pattern: str
                ) -> subprocess.CompletedProcess[str]:
                    return subprocess.run(
                        [
                            "git",
                            "grep",
                            "-n",
                            "--no-color",
                            regex_type,
                            "-e",
                            pattern,
                            "--",
                            str(rel_path),
                        ],
                        capture_output=True,
                        text=True,
                        cwd=self.repo_root,
                        timeout=30,
                    )

                # The model writes ripgrep patterns. In git's default basic
                # regexes, "a|b" and "(a)" are literal text and match nothing.
                result = git_grep("-P", pattern)
                # ERE can accept invalid PCRE with a different meaning. Retry
                # only an unavailable or runtime-failed engine, not syntax errors.
                if result.returncode > 1 and (
                    "USE_LIBPCRE" in result.stderr
                    or "pcre2_match failed" in result.stderr
                ):
                    # Git without Perl regexes, or a file they can't read (older git
                    # stops at invalid UTF-8).
                    pcre_status, pcre_detail = _check_pcre_syntax(pattern)
                    extended_pattern: str | None = None
                    if pcre_status == "invalid":
                        # ERE may accept this pattern with another meaning, so a
                        # match would answer a question the model never asked.
                        result = subprocess.CompletedProcess(
                            result.args, 128, "", f"invalid PCRE pattern: {pcre_detail}"
                        )
                    else:
                        try:
                            extended_pattern = _to_extended_regex(pattern)
                        except ValueError as translation_error:
                            result.stderr += f"\n{translation_error}"
                    if extended_pattern is not None:
                        retry = git_grep("-E", extended_pattern)
                        # If both fail, "no Perl regexes" says nothing about the pattern.
                        if retry.returncode in (0, 1) or "USE_LIBPCRE" in result.stderr:
                            result = retry
                            syntax_note = (
                                "the pattern is valid PCRE"
                                if pcre_status == "valid"
                                else "PCRE syntax could not be validated"
                            )
                            fallback_warning = (
                                f"search may be incomplete: using ERE fallback; {syntax_note} "
                                "and ERE semantics can differ. "
                                "Unicode character classes differ: \\d matches only "
                                "ASCII digits, and \\w, \\s and [[:class:]] follow the "
                                "C library's locale rather than Unicode."
                            )
            else:
                # Fall back to ripgrep with excludes
                exclude_args = []
                for exc in DEFAULT_EXCLUDES:
                    exclude_args.extend(["--glob", f"!{exc}"])
                result = subprocess.run(
                    [
                        "rg",
                        "--line-number",
                        "--no-heading",
                        "-e",
                        pattern,
                        str(search_path),
                    ]
                    + exclude_args,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            # git grep exits 1 for "no matches" and >1 for a real error (e.g. an
            # invalid pattern); ripgrep exits 1 for "no matches" and 2 for an
            # error. A child killed by a signal reports a negative code (-9, -11).
            # Returning [] for an error reads as "the string is absent".
            lines = result.stdout.strip().split("\n") if result.stdout.strip() else []
            # Limit output to prevent token explosion
            if len(lines) > 100:
                lines = lines[:100] + [f"... ({len(lines) - 100} more matches)"]

            if result.returncode not in (0, 1):
                detail = _cap_error(
                    result.stderr.strip() or f"search failed (exit {result.returncode})"
                )
                if not lines:
                    # No hits and a failed search: a bad pattern, a killed child
                    # or an unreadable tree. None of those is "the string is
                    # absent", so say the result is unknown and don't guess why.
                    return {
                        "lines": [],
                        "error": f"search failed, results unknown: {detail}",
                    }
                # Keep the matches, but say the search did not complete: an
                # unreadable path or a killed child means some hits are missing.
                return {"lines": lines, "error": f"search incomplete: {detail}"}
            if fallback_warning:
                return {"lines": lines, "warning": fallback_warning}
            return {"lines": lines}
        except subprocess.TimeoutExpired:
            return {"lines": [], "error": "Search timed out"}
        except FileNotFoundError:
            return {"lines": [], "error": "git/ripgrep not found"}
        except Exception as e:
            return {"lines": [], "error": str(e)}

    def read(self, path: str, start: int | None = None, end: int | None = None) -> dict:
        """Read file contents with optional line range."""
        file_path = (self.repo_root / path).resolve()
        # Security: prevent path traversal attacks
        if not file_path.is_relative_to(self.repo_root):
            return {"lines": [], "error": f"Path outside repository: {path}"}
        if not file_path.exists():
            return {"lines": [], "error": f"File not found: {path}"}
        if not file_path.is_file():
            return {"lines": [], "error": f"Not a file: {path}"}

        try:
            with open(file_path, encoding="utf-8") as f:
                all_lines = f.readlines()

            # Apply line range (1-based, inclusive)
            if start is not None and end is not None:
                start_idx = max(0, start - 1)
                end_idx = min(len(all_lines), end)
                selected = all_lines[start_idx:end_idx]
                # Format with line numbers
                lines = [
                    f"{start + i}|{line.rstrip()}" for i, line in enumerate(selected)
                ]
            else:
                # Full file with line numbers
                lines = [f"{i + 1}|{line.rstrip()}" for i, line in enumerate(all_lines)]

            # Limit output
            if len(lines) > 500:
                lines = lines[:500] + [f"... ({len(all_lines) - 500} more lines)"]

            return {"lines": lines}
        except Exception as e:
            return {"lines": [], "error": str(e)}

    def analyse(
        self,
        path: str,
        pattern: str | None = None,
        max_results: int = 100,
        max_depth: int = 3,
    ) -> list[dict]:
        """List directory structure, using git-tracked files for git repos."""
        target_path = (self.repo_root / path).resolve()
        # Security: prevent path traversal attacks
        if not target_path.is_relative_to(self.repo_root):
            return [
                {
                    "name": path,
                    "path": path,
                    "type": "error",
                    "depth": 0,
                    "error": "Path outside repository",
                }
            ]
        if not target_path.exists():
            return [{"name": path, "path": path, "type": "error", "depth": 0}]

        entries: list[dict] = []
        pattern_re: re.Pattern | None = None
        if pattern:
            try:
                pattern_re = re.compile(pattern)
            except re.error as e:
                return [
                    {
                        "name": path,
                        "path": path,
                        "type": "error",
                        "depth": 0,
                        "error": f"Invalid regex pattern: {e}",
                    }
                ]

        # For git repos, use git ls-files to only show tracked files
        if self._is_git_repo:
            return self._analyse_git(target_path, pattern_re, max_results, max_depth)

        # Fall back to filesystem walk for non-git repos
        def walk(p: Path, depth: int = 0):
            if depth > max_depth or len(entries) >= max_results:
                return

            try:
                items = sorted(p.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))
            except PermissionError:
                return

            for item in items:
                # Skip excluded patterns
                if any(
                    item.name == exc or item.name.endswith(exc)
                    for exc in DEFAULT_EXCLUDES
                ):
                    continue

                rel_path = str(item.relative_to(self.repo_root))

                # Apply pattern filter
                if pattern_re and not pattern_re.search(item.name):
                    if item.is_file():
                        continue

                entry = {
                    "name": item.name,
                    "path": rel_path,
                    "type": "dir" if item.is_dir() else "file",
                    "depth": depth,
                }
                entries.append(entry)

                if len(entries) >= max_results:
                    return

                if item.is_dir():
                    walk(item, depth + 1)

        walk(target_path)
        return entries

    def _analyse_git(
        self,
        target_path: Path,
        pattern_re: re.Pattern | None,
        max_results: int,
        max_depth: int,
    ) -> list[dict]:
        """Analyse using git-tracked files only."""
        git_files = self._get_git_files()
        rel_target = (
            target_path.relative_to(self.repo_root)
            if target_path != self.repo_root
            else Path(".")
        )
        target_prefix = str(rel_target) + "/" if str(rel_target) != "." else ""

        # Filter files under target path
        relevant_files = []
        for f in git_files:
            if target_prefix and not f.startswith(target_prefix):
                continue
            # Remove target prefix to get relative path from target
            rel_from_target = f[len(target_prefix) :] if target_prefix else f
            if not rel_from_target:
                continue
            relevant_files.append((f, rel_from_target))

        # Build directory tree from file paths
        entries: list[dict] = []
        seen_dirs: set[str] = set()

        for full_path, rel_path in sorted(relevant_files):
            parts = rel_path.split("/")
            depth = len(parts) - 1

            # Skip if too deep
            if depth > max_depth:
                continue

            # Add parent directories
            for i in range(len(parts) - 1):
                dir_path = "/".join(parts[: i + 1])
                if dir_path not in seen_dirs and len(entries) < max_results:
                    seen_dirs.add(dir_path)
                    name = parts[i]
                    if pattern_re and not pattern_re.search(name):
                        continue
                    entries.append(
                        {
                            "name": name,
                            "path": (target_prefix + dir_path)
                            if target_prefix
                            else dir_path,
                            "type": "dir",
                            "depth": i,
                        }
                    )

            # Add file
            if len(entries) < max_results:
                name = parts[-1]
                if pattern_re and not pattern_re.search(name):
                    continue
                entries.append(
                    {
                        "name": name,
                        "path": full_path,
                        "type": "file",
                        "depth": depth,
                    }
                )

        return entries[:max_results]

    def _normalize_finish_path(self, path: str) -> str:
        """Strip the repo_root prefix if the model included it.

        e.g., "home/user/project/file.md" -> "file.md"
        """
        repo_root_str = str(self.repo_root)
        if path.startswith(repo_root_str):
            return path[len(repo_root_str) :].lstrip("/")
        if path.startswith(repo_root_str.lstrip("/")):
            # Handle missing leading slash: "home/user/..." -> strip it
            return path[len(repo_root_str.lstrip("/")) :].lstrip("/")
        return path

    def _ambiguous_finish_entries(
        self, ambiguities: list[dict]
    ) -> tuple[dict[int, int], list[ResolvedFile]]:
        """Find unquoted comma runs that name a real file when taken literally.

        Returns the entry indexes to skip (mapped to their ambiguity) and one
        explicit message per ambiguity, so that neither the literal file nor the
        file list is silently chosen.
        """
        skipped: dict[int, int] = {}
        messages: dict[int, ResolvedFile] = {}
        for number, ambiguity in enumerate(ambiguities):
            if "overflow_entries" in ambiguity:
                for entry in ambiguity["overflow_entries"]:
                    skipped.setdefault(entry, number)
                messages[number] = ResolvedFile(
                    path=ambiguity["text"],
                    content=(
                        f"# Ambiguous finish entry: {ambiguity['overflow']}; nothing "
                        "was returned for these files. Separate the files with "
                        "spaces or backtick-quote literal names."
                    ),
                )
                continue
            existing = []
            for literal in ambiguity["literals"]:
                try:
                    candidate = (
                        self.repo_root / self._normalize_finish_path(literal)
                    ).resolve()
                    if candidate.is_relative_to(self.repo_root) and candidate.is_file():
                        existing.append(literal)
                        for entry in ambiguity["entries"][literal]:
                            skipped.setdefault(entry, number)
                except (OSError, RuntimeError):
                    # A speculative filename (e.g. a symlink loop) must not
                    # prevent reading the explicitly requested file list.
                    continue
            if not existing:
                continue
            quoted = ", ".join(f"`{literal}`" for literal in existing)
            messages[number] = ResolvedFile(
                path=existing[0],
                content=(
                    f"# Ambiguous finish entry: {ambiguity['text']!r} is either a "
                    f"comma-separated file list or the literal file name "
                    f"{existing[0]!r}; nothing was returned for the ambiguous "
                    "alternatives. Backtick-quote "
                    f"the file name ({quoted}) to select a literal file, or "
                    "separate the files with spaces to select the list."
                ),
            )
        return skipped, [messages[n] for n in sorted(messages)]

    def resolve_finish_files(
        self, files: list[dict], ambiguities: list[dict] | None = None
    ) -> list[ResolvedFile]:
        """Read file ranges specified in a finish command."""
        resolved: list[ResolvedFile] = []
        skipped: dict[int, int] = {}
        if ambiguities:
            skipped, resolved = self._ambiguous_finish_entries(ambiguities)
        for index, file_spec in enumerate(files):
            if index in skipped:
                continue
            path = file_spec["path"]
            ranges = file_spec.get("lines", [])

            path = self._normalize_finish_path(path)

            file_path = (self.repo_root / path).resolve()
            # Security: prevent path traversal attacks
            if not file_path.is_relative_to(self.repo_root):
                resolved.append(
                    ResolvedFile(
                        path=path, content=f"# Path outside repository: {path}"
                    )
                )
                continue
            if not ranges and not file_path.is_file():
                continue  # a stray word after "finish", not a file
            if not file_path.exists():
                resolved.append(
                    ResolvedFile(path=path, content=f"# File not found: {path}")
                )
                continue

            try:
                with open(file_path, encoding="utf-8") as f:
                    all_lines = f.readlines()

                # Collect all requested ranges
                content_lines = []
                for start, end in ranges:
                    start_idx = max(0, start - 1)
                    end_idx = min(len(all_lines), end)
                    for line in all_lines[start_idx:end_idx]:
                        content_lines.append(line.rstrip())
                    content_lines.append("")  # Separator between ranges
                if not ranges:
                    # The whole file, with the same limit as read()
                    content_lines = [line.rstrip() for line in all_lines[:500]]
                    if len(all_lines) > 500:
                        content_lines.append(f"... ({len(all_lines) - 500} more lines)")

                resolved.append(
                    ResolvedFile(path=path, content="\n".join(content_lines))
                )
            except Exception as e:
                resolved.append(
                    ResolvedFile(path=path, content=f"# Error reading {path}: {e}")
                )

        return resolved


def _call_morph_api(messages: list[dict], api_key: str) -> str:
    """Call the Morph warp-grep API."""
    logger.info("Calling Morph API: %d messages", len(messages))
    with httpx.Client(timeout=TIMEOUT_MS / 1000) as client:
        response = client.post(
            "https://api.morphllm.com/v1/chat/completions",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            json={
                "model": "morph-warp-grep",
                "messages": messages,
                "temperature": 0.0,
                "max_tokens": 1024,
            },
        )
        response.raise_for_status()
        data = response.json()
        return str(data["choices"][0]["message"]["content"])


def warp_grep_search(
    query: str,
    repo_root: str | Path = ".",
    api_key: str | None = None,
) -> list[ResolvedFile]:
    """
    Search a codebase using Morph's warp-grep agentic search.

    Args:
        query: Natural language query describing what code to find
        repo_root: Root directory of the repository to search
        api_key: Morph API key (defaults to MORPH_API_KEY env var)

    Returns:
        List of ResolvedFile with path and content of relevant code
    """
    if api_key is None:
        # Try gptme config first, then fall back to os.environ
        try:
            from gptme.config import get_config

            api_key = get_config().get_env("MORPH_API_KEY")
        except ImportError:
            api_key = os.environ.get("MORPH_API_KEY")
    if not api_key:
        raise ValueError(
            "MORPH_API_KEY not set. Get one at https://morphllm.com/dashboard"
        )

    provider = LocalProvider(repo_root)

    # Build initial messages
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"<query>{query}</query>"},
    ]

    # Add initial repo state
    initial_entries = provider.analyse(".", max_results=50)
    dirs = [e["name"] for e in initial_entries if e["type"] == "dir"]
    files = [e["name"] for e in initial_entries if e["type"] == "file"]
    messages.append(
        {
            "role": "user",
            "content": f"<repo_root>{provider.repo_root}</repo_root>\n<top_dirs>{', '.join(dirs)}</top_dirs>\n<top_files>{', '.join(files)}</top_files>",
        }
    )

    # Agent loop
    for turn in range(1, MAX_TURNS + 1):
        # Call model
        response = _call_morph_api(messages, api_key)
        messages.append({"role": "assistant", "content": response})

        # Parse tool calls
        tool_calls = parse_tool_calls(response)
        if not tool_calls:
            break

        # Check for finish first
        finish_call = next((c for c in tool_calls if c.name == "finish"), None)
        if finish_call:
            return provider.resolve_finish_files(
                finish_call.arguments.get("files", []),
                finish_call.arguments.get("ambiguities"),
            )

        # Execute all tools
        results = []
        for call in tool_calls:
            if call.name == "grep":
                r = provider.grep(call.arguments["pattern"], call.arguments["path"])
                if r.get("error") and r.get("lines"):
                    output = "\n".join(r["lines"]) + "\n\n" + r["error"]
                else:
                    output = r.get("error") or "\n".join(r["lines"]) or "no matches"
                if r.get("warning"):
                    output += "\n\n" + r["warning"]
            elif call.name == "read":
                r = provider.read(
                    call.arguments["path"],
                    call.arguments.get("start"),
                    call.arguments.get("end"),
                )
                output = r.get("error") or "\n".join(r["lines"]) or "(empty)"
            elif call.name == "analyse":
                entries = provider.analyse(
                    call.arguments["path"],
                    call.arguments.get("pattern"),
                )
                output = format_analyse_tree(entries)
            else:
                output = f"Unknown tool: {call.name}"

            results.append(format_tool_result(call.name, call.arguments, output))

        # Feed results back
        messages.append(
            {"role": "user", "content": "\n".join(results) + format_turn_message(turn)}
        )

    return []  # No results if we exhaust turns without finish


# File extension to language mapping for syntax highlighting
EXT_TO_LANG = {
    ".py": "python",
    ".js": "javascript",
    ".ts": "typescript",
    ".jsx": "jsx",
    ".tsx": "tsx",
    ".rs": "rust",
    ".go": "go",
    ".rb": "ruby",
    ".java": "java",
    ".c": "c",
    ".cpp": "cpp",
    ".h": "c",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".php": "php",
    ".swift": "swift",
    ".kt": "kotlin",
    ".scala": "scala",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "zsh",
    ".fish": "fish",
    ".ps1": "powershell",
    ".sql": "sql",
    ".html": "html",
    ".css": "css",
    ".scss": "scss",
    ".sass": "sass",
    ".less": "less",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".xml": "xml",
    ".md": "markdown",
    ".rst": "rst",
    ".tex": "latex",
    ".vim": "vim",
    ".lua": "lua",
    ".r": "r",
    ".R": "r",
    ".jl": "julia",
    ".ex": "elixir",
    ".exs": "elixir",
    ".erl": "erlang",
    ".hs": "haskell",
    ".ml": "ocaml",
    ".clj": "clojure",
    ".lisp": "lisp",
    ".el": "elisp",
    ".dockerfile": "dockerfile",
    ".tf": "terraform",
    ".hcl": "hcl",
    ".nix": "nix",
    ".zig": "zig",
    ".v": "v",
    ".nim": "nim",
    ".cr": "crystal",
    ".d": "d",
    ".ada": "ada",
    ".f90": "fortran",
    ".f95": "fortran",
    ".pl": "perl",
    ".pm": "perl",
    ".awk": "awk",
    ".sed": "sed",
    ".proto": "protobuf",
    ".graphql": "graphql",
    ".gql": "graphql",
}


def _get_language(path: str) -> str:
    """Get syntax highlighting language from file path."""
    from pathlib import Path

    ext = Path(path).suffix.lower()
    # Handle special cases
    name = Path(path).name.lower()
    if name == "dockerfile":
        return "dockerfile"
    if name == "makefile":
        return "makefile"
    if name.endswith(".mk"):
        return "makefile"
    return EXT_TO_LANG.get(ext, "")


# Tool function for gptme
def warp_grep(query: str, repo_root: str = ".") -> str:
    """
    Search a codebase using Morph's warp-grep agentic search.

    Args:
        query: Natural language query describing what code to find
        repo_root: Root directory of the repository to search (default: current dir)

    Returns:
        Formatted string with relevant code snippets
    """
    try:
        results = warp_grep_search(query, repo_root)
        if not results:
            return "No relevant code found for the query."

        output_parts = []
        for file in results:
            lang = _get_language(file.path)
            output_parts.append(f"### {file.path}\n```{lang}\n{file.content}\n```")

        return "\n\n".join(output_parts)
    except ValueError as e:
        return f"Error: {e}"
    except httpx.HTTPStatusError as e:
        return f"API Error: {e.response.status_code} - {e.response.text}"
    except Exception as e:
        return f"Error: {e}"


# Tool specification for gptme
TOOL_INSTRUCTIONS = """
Search codebases using Morph's warp-grep agentic search.

Warp Grep uses AI to intelligently explore code repositories over multiple turns,
finding relevant code snippets for natural language queries.

Requires: MORPH_API_KEY environment variable (get one at https://morphllm.com/dashboard)

### Examples

Search for authentication code:
```ipython
warp_grep("Find where authentication tokens are validated")
```

Search in a specific directory:
```ipython
warp_grep("Find all API endpoints", "/path/to/project")
```

Find error handling patterns:
```ipython
warp_grep("How are database connection errors handled?")
```
"""

warp_grep_tool = ToolSpec(
    name="warp_grep",
    desc="Agentic code search using Morph's warp-grep",
    instructions=TOOL_INSTRUCTIONS,
    functions=[warp_grep],
)
