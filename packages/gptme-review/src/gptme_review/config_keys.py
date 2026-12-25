"""Tell a new gptme config key apart from other `name: type` lines.

The gptme/gptme self-merge gate asks a person about new config schema keys,
declared as dataclass fields in gptme/config/. A private field (`_saved_tools`)
or a line inside a function (a parameter, a local, docstring prose) is not one
(gptme/gptme#7155).
"""

from __future__ import annotations

import re

_FIELD_RE = re.compile(r"^(\s{4,})([A-Za-z_][A-Za-z0-9_]*)\s*:\s*\S")
_DEF_RE = re.compile(r"\s*(?:async\s+)?def\s")
_CLASS_RE = re.compile(r"\s*class\s")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _inside_function(before: list[str], indent: int) -> bool:
    """True when a `def` encloses the line before any `class` does.

    Walks up the enclosing blocks visible in the hunk. A class, or running out
    of hunk, means it may be a field, so the caller keeps counting it. So does
    a `def` that an open triple-quoted string above it may hold (docstring
    prose such as "def thing").
    """
    for i in range(len(before) - 1, -1, -1):
        line = before[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or _indent(line) >= indent:
            continue
        if stripped[0] in ")]}":
            continue  # closes a wrapped signature at the `def` indent; not a block
        if _DEF_RE.match(line):
            quotes = sum(s.count('"""') + s.count("'''") for s in before[:i])
            return quotes % 2 == 0
        if _CLASS_RE.match(line):
            return False
        indent = _indent(line)
    return False


def new_config_keys(patch: str | None) -> list[str]:
    """Names of fields a patch may add to a config dataclass."""
    keys: list[str] = []
    post: list[str] = []  # the hunk's post-image so far: context and added lines
    for line in (patch or "").splitlines():
        if line.startswith("@@"):
            post = []
            continue
        sign, text = line[:1], line[1:]
        if sign not in (" ", "+"):
            continue
        match = _FIELD_RE.match(text) if sign == "+" else None
        if (
            match
            and not match[2].startswith("_")
            and not _inside_function(post, len(match[1]))
        ):
            keys.append(match[2])
        post.append(text)
    return keys


def adds_config_key(patch: str | None) -> bool:
    return bool(new_config_keys(patch))
