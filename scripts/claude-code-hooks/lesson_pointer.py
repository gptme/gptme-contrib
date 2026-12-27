"""Pointer rendering for matched lessons (ErikBjare/bob#2164).

With ``CONTEXT_RENDER_MODE=pointer`` (the same switch as the session-start
context index, so one pilot arm covers both surfaces) a lesson renders as its
verbatim ``## Rule`` section plus its source path instead of the full body.
Pure helpers; ``match-lessons.py`` owns dedup, state and receipts.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

POINTER_MODE_ENV = "CONTEXT_RENDER_MODE"
_RULE_HEADING_RE = re.compile(r"^##[ \t]+Rule[ \t]*$", re.MULTILINE)
_NEXT_HEADING_RE = re.compile(r"^#{1,2}[ \t]+\S")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def pointer_mode() -> bool:
    """True when lessons render as Rule + path instead of the full body."""
    return os.environ.get(POINTER_MODE_ENV, "").strip() == "pointer"


def extract_rule(body: object) -> str | None:
    """Return the text of the body's ``## Rule`` section, or None.

    The section runs to the next level-1/2 heading outside a fenced block, so
    a multi-paragraph rule (``###`` sub-headings, code fences) stays whole. A
    missing or empty section returns None and the caller keeps the full body:
    a pointer must never drop the rule.
    """
    if not isinstance(body, str):
        return None
    # Ambiguous Markdown keeps the full body rather than selecting a hidden
    # Rule from an authoring comment. No HTML parser is needed for fallback.
    if "<!--" in body:
        return None
    rule_lines: list[str] | None = None
    fence: str | None = None
    for line in body.splitlines(keepends=True):
        marker = _FENCE_RE.match(line)
        if fence is not None:
            if (
                marker is not None
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not marker[2].strip()
            ):
                fence = None
        elif marker is not None:
            fence = marker[1]
        elif rule_lines is None:
            if _RULE_HEADING_RE.fullmatch(line.rstrip("\r\n")):
                rule_lines = []
            continue
        elif _NEXT_HEADING_RE.match(line):
            break
        if rule_lines is not None:
            rule_lines.append(line)
    if rule_lines is None:
        return None
    return "".join(rule_lines).strip() or None


def render_lesson_pointer(m: dict, rule: str) -> list[str]:
    """Context lines for one lesson pointer; the ``*Source:`` line keys dedup."""
    return [
        f"### {m['title']} (lesson pointer)",
        f"*Source: {m['path']}*",
        f"**Rule**: {rule}",
        f"*Full lesson (context, detection, pattern): `{m['path']}`*",
        "",
    ]


def pointer_fetch_hits(pointed: list, tool_name: object, tool_input: object) -> list:
    """Pointed paths this tool call reads: Read by exact path, Bash by mention.

    Only these two channels are visible to the hook, so a read through any
    other channel is unknown, not zero.
    """
    if not pointed or not isinstance(tool_input, dict):
        return []
    if tool_name == "Read":
        target = tool_input.get("file_path")
        if not isinstance(target, str) or not target:
            return []
        resolved = os.path.realpath(target)
        return [p for p in pointed if p == target or os.path.realpath(p) == resolved]
    if tool_name == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str):
            return [p for p in pointed if p in command]
    return []


def record_fetches(
    receipts_file: Path,
    session_id: str,
    pointed: list,
    hook_input: dict,
    receipt_version: int,
) -> int:
    """Append a ``pointer_fetch`` receipt per pointed document this call reads.

    A pointer being emitted is not a fetch; this records the observable read,
    with the body size so demand-loaded bytes count against the savings.
    Returns receipts written. Fail-open: logging never affects the hook.
    """
    try:
        tool_name = hook_input.get("tool_name", "")
        hits = pointer_fetch_hits(pointed, tool_name, hook_input.get("tool_input"))
        for path in hits:
            try:
                size: int | None = os.path.getsize(path)
            except OSError:
                size = None
            record = {
                "record_type": "pointer_fetch",
                "receipt_version": receipt_version,
                "session_id": session_id,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "path": path,
                "tool": tool_name,
                "body_bytes": size,
                "render_mode": "pointer" if pointer_mode() else "full",
            }
            with open(receipts_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        return len(hits)
    except Exception:
        return 0
