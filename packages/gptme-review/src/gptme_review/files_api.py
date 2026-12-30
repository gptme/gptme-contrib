"""Unified diff from GitHub's list-files endpoint, for PRs ``gh pr diff`` refuses."""

from __future__ import annotations

import json
import re
import sys

#: The list-files endpoint stops here without saying that more files changed.
LISTING_LIMIT = 3000

_QUOTED = re.compile(r'[\x00-\x1f\x7f"\\]')


def _section(entry: dict) -> str | None:
    """One file of the PR files API as a diff section; ``None`` if it can't be shown whole."""
    path = entry.get("filename")
    if not path:
        return None
    old = entry.get("previous_filename") or path
    # git quotes such a name. Written raw, a line break starts another header line,
    # a tab ends the name early for whoever reads the diff, and a quote or backslash
    # makes them unquote it into another name.
    if any(name.splitlines() != [name] or _QUOTED.search(name) for name in (old, path)):
        return None
    status = entry.get("status")
    header = f"diff --git a/{old} b/{path}\n"
    if old != path:
        # A copy has a previous name too, but that file is still there, unchanged.
        verb = "copy" if status == "copied" else "rename"
        header += f"{verb} from {old}\n{verb} to {path}\n"
    patch = entry.get("patch")
    if patch:
        before = "/dev/null" if status == "added" else f"a/{old}"
        after = "/dev/null" if status == "removed" else f"b/{path}"
        return f"{header}--- {before}\n+++ {after}\n{patch}"
    # GitHub also leaves ``patch`` out of large text diffs. Only a file with no
    # changed lines (binary, empty, rename, copy, mode) has nothing to show.
    if entry.get("changes") != 0:
        return None
    # In words, not as git's ``new file mode``: the API doesn't give the mode.
    if status in ("added", "removed"):
        return f"{header}File {status}, no text diff: binary or empty file"
    return f"{header}No text diff: binary file, empty file, rename, copy or mode change"


def diff_from_listing(listing: str) -> str:
    """The diff for one JSON object per line, or ``""`` if any file's text is missing."""
    blocks: list[str] = []
    missing: list[str] = []
    # Not splitlines(): jq prints U+2028 and the like unescaped inside a patch.
    for ln in listing.split("\n"):
        ln = ln.strip()
        if not ln:
            continue
        try:
            entry = json.loads(ln)
        except json.JSONDecodeError:
            return ""
        section = _section(entry)
        if section is None:
            missing.append(str(entry.get("filename")))
        else:
            blocks.append(section)
    if missing:
        print(
            f"files API: no diff text for {len(missing)} changed file(s): "
            f"{', '.join(map(repr, missing[:5]))}",
            file=sys.stderr,
        )
        return ""
    if len(blocks) >= LISTING_LIMIT:
        print(f"files API: listing stops at {LISTING_LIMIT} files", file=sys.stderr)
        return ""
    # End every block with a newline (a patch usually lacks a final one), so
    # the result is a terminated unified diff like ``gh pr diff`` output.
    return "".join(b if b.endswith("\n") else f"{b}\n" for b in blocks)
