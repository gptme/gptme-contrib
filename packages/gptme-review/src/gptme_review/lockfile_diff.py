"""Shrink a lockfile's diff section to the lines a reviewer needs.

A lockfile diff is mostly hashes and per-platform artifact lines, but it also
decides what gets installed: a ``source`` swapped to a git URL or a ``registry``
pointed at another index lives here and nowhere else. So this drops only lines
it can prove are noise and keeps everything else verbatim. An unknown shape is
kept, never dropped (gptme/gptme-contrib#2724).

A section still over :data:`MAX_SECTION_CHARS` after that is reduced to package
origins, so a regenerated lockfile cannot push the code next to it over the size
gate (gptme/gptme-contrib#1416). Origins have no cap: too many of them leaves
the pull request unreviewable rather than unreviewed.
"""

from __future__ import annotations

import fnmatch
import re
from collections import Counter
from collections.abc import Sequence

LOCKFILE_PATTERNS: tuple[str, ...] = (
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "composer.lock",
    "Gemfile.lock",
    "go.sum",
    "flake.lock",
)

MAX_SECTION_CHARS = 60_000
#: Unchanged lines kept on each side of a shown change.
_CONTEXT_LINES = 3

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_DIGEST = r"(?:sha(?:1|256|384|512)[:-][A-Za-z0-9+/=]{16,}|[0-9a-f]{32,128})"

#: A line that is nothing but a content hash.
_HASH_LINE = re.compile(
    r'\s*"?(?:checksum|integrity|content-hash|shasum|narHash)"?\s*[:=]?\s*'
    rf'"?(?:10c?\d/)?{_DIGEST}"?,?\s*'
)
#: Inline hash/size fields of an artifact entry.
_HASH_FIELD = re.compile(
    rf',? ?(?:hash = "{_DIGEST}"|size = \d+|upload-time = "[0-9TZ:.+-]+")'
)
#: One wheel/sdist entry, after the hash fields are gone. The whole line must
#: match and the host is fixed, so nothing else can ride along.
_ARTIFACT = re.compile(
    r'\s*(?:sdist = )?\{ ?(?:url = "https://files\.pythonhosted\.org/packages/'
    r'[0-9a-f/]+/|file = ")([A-Za-z0-9_.+!-]+?)(\.whl|\.tar\.gz|\.zip)" ?\},?\s*'
)

#: A line that can say where a package comes from...
_ORIGIN = re.compile(
    r"://|@|\b(?:source|registry|git|url|path|file|link|editable|virtual|directory"
    r"|resolved|remote|owner|repo|index)\b",
    re.IGNORECASE,
)
#: ...unless the whole line names the ecosystem's default index.
_DEFAULT_ORIGIN = re.compile(
    r"\s*(?:"
    r'source = \{ registry = "https://pypi\.org/simple" \}'
    r'|source = "registry\+https://github\.com/rust-lang/crates\.io-index"'
    r'|"resolved": "https://registry\.npmjs\.org/[A-Za-z0-9@%._/+-]+\.tgz",?'
    r")\s*"
)


def is_lockfile(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(name, pat) for pat in LOCKFILE_PATTERNS)


def _artifact_release(entry: str) -> tuple[str, str] | None:
    """``(project, version)`` of a wheel/sdist on the default index, else None."""
    m = _ARTIFACT.fullmatch(entry)
    if not m:
        return None
    stem, ext = m.groups()
    project, _, rest = stem.partition("-") if ext == ".whl" else stem.rpartition("-")
    return project.lower().replace("_", "-"), rest.split("-", 1)[0]


def _noise_in_run(run: Sequence[str], origins_only: bool) -> set[int]:
    """Indexes of droppable lines in one block of consecutive ``+``/``-`` lines."""
    noise: set[int] = set()
    entries = {i: _HASH_FIELD.sub("", ln[1:]) for i, ln in enumerate(run)}
    # Same entry on both sides, only its hash/size fields differ.
    hashed = [i for i, ln in enumerate(run) if entries[i] != ln[1:]]
    old = Counter(entries[i] for i in hashed if run[i][0] == "-")
    new = Counter(entries[i] for i in hashed if run[i][0] == "+")
    unchanged = {"-": old & new, "+": old & new}
    seen: set[tuple[str, tuple[str, str]]] = set()
    for i, ln in enumerate(run):
        sign, entry = ln[0], entries[i]
        if _HASH_LINE.fullmatch(ln[1:]):
            noise.add(i)
        elif i in hashed and unchanged[sign][entry] > 0:
            unchanged[sign][entry] -= 1
            noise.add(i)
        elif release := _artifact_release(entry):
            # One line per release is enough; another project or version is a
            # different key, so a foreign artifact still shows.
            if (sign, release) in seen:
                noise.add(i)
            seen.add((sign, release))
        if origins_only and (
            not _ORIGIN.search(entry) or _DEFAULT_ORIGIN.fullmatch(entry)
        ):
            noise.add(i)
    return noise


def _condense_hunk(header: str, body: Sequence[str], origins_only: bool) -> list[str]:
    m = _HUNK_RE.match(header.rstrip("\r\n"))
    if not m:
        return [header, *body]
    drop: set[int] = set()
    i = 0
    while i < len(body):
        j = i
        while j < len(body) and body[j][:1] in ("+", "-"):
            j += 1
        if j > i:
            run = [ln.rstrip("\r\n") for ln in body[i:j]]
            drop |= {i + k for k in _noise_in_run(run, origins_only)}
        i = max(j, i + 1)
    shown = [k for k, ln in enumerate(body) if ln[:1] in ("+", "-") and k not in drop]
    near = {k + d for k in shown for d in range(-_CONTEXT_LINES, _CONTEXT_LINES + 1)}
    drop |= {k for k in range(len(body)) if k not in near}
    # Re-emit what is left as hunks with exact line numbers, so inline-comment
    # anchors stay valid.
    out: list[str] = []
    old, new, section = int(m[1]) + (m[2] == "0"), int(m[3]) + (m[4] == "0"), m[5]
    piece: list[str] = []
    start = (old, new)

    def flush() -> None:
        if any(ln[:1] in ("+", "-") for ln in piece):
            n_old = sum(ln[:1] in ("-", " ") for ln in piece)
            n_new = sum(ln[:1] in ("+", " ") for ln in piece)
            # git numbers an empty side by the line before it.
            a, b = start[0] - (n_old == 0), start[1] - (n_new == 0)
            out.append(f"@@ -{a},{n_old} +{b},{n_new} @@{section}\n")
            out.extend(piece)
        piece.clear()

    for k, ln in enumerate(body):
        if k in drop:
            flush()
        else:
            if not piece:
                start = (old, new)
            piece.append(ln)
        old += ln[:1] in ("-", " ")
        new += ln[:1] in ("+", " ")
    flush()
    return out


def condense_lockfile_section(lines: Sequence[str]) -> list[str]:
    """Reduce one ``diff --git`` section. ``[]`` when only noise changed.

    A section without hunks (rename, mode change, binary) is returned whole.
    """
    starts = [i for i, ln in enumerate(lines) if ln.startswith("@@ ")]
    if not starts:
        return list(lines)
    for origins_only in (False, True):
        kept: list[str] = []
        for start, end in zip(starts, [*starts[1:], len(lines)], strict=True):
            kept += _condense_hunk(lines[start], lines[start + 1 : end], origins_only)
        if sum(map(len, kept)) <= MAX_SECTION_CHARS:
            break
    return [*lines[: starts[0]], *kept] if kept else []
