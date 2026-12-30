"""Unified diff from GitHub's list-files endpoint, for PRs ``gh pr diff`` refuses."""

from __future__ import annotations

import json
import re
import sys

#: The list-files endpoint stops here without saying that more files changed.
LISTING_LIMIT = 3000

_QUOTED = re.compile(r'[\x00-\x1f\x7f"\\]')
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _patch_is_whole(patch: str, changes: object) -> bool:
    """Whether every hunk of ``patch`` has all the lines its header counts.

    GitHub cuts a long patch without saying so, so a patch that is there is not
    necessarily all of it. A cut inside a hunk leaves fewer lines than the header
    counts; a cut between hunks leaves fewer changed lines than ``changes``.
    """
    old = new = changed = 0
    lines = patch.split("\n")
    if lines[-1] == "":  # the end of a final newline is not a line
        lines.pop()
    for line in lines:
        if m := _HUNK.match(line):
            if old or new:
                return False
            old = int(1 if m[1] is None else m[1])
            new = int(1 if m[2] is None else m[2])
        elif line.startswith("\\"):  # "\ No newline at end of file"
            continue
        elif not (old or new):
            if line:  # text outside a hunk
                return False
        elif line.startswith("-"):
            old -= 1
            changed += 1
        elif line.startswith("+"):
            new -= 1
            changed += 1
        else:  # context; a blank one may have lost its leading space
            old -= 1
            new -= 1
        if old < 0 or new < 0:
            return False
    return not (old or new) and (changes is None or changes == changed)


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
        if not _patch_is_whole(patch, entry.get("changes")):
            return None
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
