"""Publisher-side gate for an agent-produced patch.

The publisher treats the transferred patch as data. This module accepts a
deliberately narrow subset of ``git diff`` output and refuses everything else
before any Git command runs with publication authority:

- only modifications, additions and deletions of regular, non-executable files
  (mode 100644); no renames, copies, mode changes, symlinks (120000),
  submodules (160000) or binary patches;
- only plain relative paths: no quoting/escapes, absolute paths, ``..``, empty
  or ``.`` components, control characters or backslashes;
- no Git metadata or Git-behaviour files (``.git`` in any case or NTFS alias,
  ``.gitmodules``, ``.gitattributes``) and no CI definitions (``.github/``);
- header, ``---`` and ``+++`` names must agree, hunk bodies must contain only
  diff lines, and size/file counts are bounded.

``check_tree`` then verifies the paths against the *trusted* checkout: no
existing component may be a symlink, and a modified or deleted target must be a
regular file. ``apply_patch`` applies with Git's user/system config and hooks
disabled. Nothing here runs repository code, tests, hooks or a model.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

MAX_BYTES = 1_000_000
MAX_FILES = 200
HEADER = re.compile(r"^diff --git a/(\S+) b/(\S+)$")
HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@(?: .*)?$")
ALLOWED_EXTENDED = re.compile(
    r"^(index [0-9a-f]+\.\.[0-9a-f]+(?: 100644)?|new file mode 100644|deleted file mode 100644)$"
)
DENIED_NAMES = {".gitmodules", ".gitattributes"}
DENIED_TOP = {".github"}


class PatchRefused(ValueError):
    """The patch is outside the accepted subset; nothing was applied."""


@dataclass(frozen=True)
class FileChange:
    path: str
    kind: str  # "modify" | "add" | "delete"


def _is_git_dir_alias(component: str) -> bool:
    c = component.casefold().rstrip(" .")
    return c == ".git" or c.startswith("git~")


def check_path(path: str) -> None:
    if not path or len(path) > 4096:
        raise PatchRefused(f"bad path length: {path!r}")
    if (
        path.startswith("/")
        or "\\" in path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
    ):
        raise PatchRefused(f"unsafe path characters: {path!r}")
    parts = path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise PatchRefused(f"non-canonical path component in {path!r}")
        if _is_git_dir_alias(part):
            raise PatchRefused(f"git metadata path: {path!r}")
        if part.casefold() in DENIED_NAMES:
            raise PatchRefused(f"git behaviour file: {path!r}")
    if parts[0].casefold() in DENIED_TOP:
        raise PatchRefused(f"CI definition path: {path!r}")


def parse_patch(
    text: str, *, max_bytes: int = MAX_BYTES, max_files: int = MAX_FILES
) -> list[FileChange]:
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise PatchRefused("patch is not valid UTF-8 text") from None
    if size > max_bytes:
        raise PatchRefused("patch too large")
    if "\x00" in text or "\r" in text:
        raise PatchRefused("NUL or CR in patch")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    changes: list[FileChange] = []
    seen: set[str] = set()
    i = 0
    if not lines:
        raise PatchRefused("empty patch")
    while i < len(lines):
        m = HEADER.match(lines[i])
        if not m:
            raise PatchRefused(f"expected diff --git header at line {i + 1}")
        a, b = m.groups()
        if a != b:
            raise PatchRefused(f"rename/copy not accepted: {a!r} -> {b!r}")
        check_path(a)
        if a.casefold() in seen:
            raise PatchRefused(f"path appears twice: {a!r}")
        seen.add(a.casefold())
        i += 1
        kind = "modify"
        while i < len(lines) and not lines[i].startswith(("--- ", "diff --git ")):
            ext = lines[i]
            if not ALLOWED_EXTENDED.match(ext):
                raise PatchRefused(
                    f"extended header not accepted for {a!r}: {ext[:60]!r}"
                )
            if ext.startswith("new file"):
                kind = "add"
            elif ext.startswith("deleted file"):
                kind = "delete"
            i += 1
        if (
            i + 1 >= len(lines)
            or not lines[i].startswith("--- ")
            or not lines[i + 1].startswith("+++ ")
        ):
            raise PatchRefused(
                f"no textual hunks for {a!r} (binary or mode-only change)"
            )
        want_old = "/dev/null" if kind == "add" else f"a/{a}"
        want_new = "/dev/null" if kind == "delete" else f"b/{a}"
        if lines[i][4:] != want_old or lines[i + 1][4:] != want_new:
            raise PatchRefused(f"---/+++ names disagree with header for {a!r}")
        i += 2
        hunks = 0
        # Consume exactly the declared line counts: anything left over could be
        # parsed by git apply as another (traditional) patch header.
        while i < len(lines) and not lines[i].startswith("diff --git "):
            h = HUNK.match(lines[i])
            if not h:
                raise PatchRefused(f"expected hunk header for {a!r}: {lines[i][:60]!r}")
            old_n = int(h.group(1) or 1)
            new_n = int(h.group(2) or 1)
            hunks += 1
            i += 1
            while old_n > 0 or new_n > 0:
                if i >= len(lines):
                    raise PatchRefused(f"truncated hunk for {a!r}")
                tag = lines[i][:1]
                if tag == " ":
                    old_n, new_n = old_n - 1, new_n - 1
                elif tag == "-":
                    old_n -= 1
                elif tag == "+":
                    new_n -= 1
                elif tag != "\\":
                    raise PatchRefused(
                        f"unexpected line in hunk body for {a!r}: {lines[i][:60]!r}"
                    )
                if old_n < 0 or new_n < 0:
                    raise PatchRefused(f"hunk line counts exceeded for {a!r}")
                i += 1
            if i < len(lines) and lines[i].startswith("\\"):
                i += 1
        if hunks == 0:
            raise PatchRefused(f"no hunks for {a!r}")
        changes.append(FileChange(a, kind))
        if len(changes) > max_files:
            raise PatchRefused("too many files")
    return changes


def check_tree(root: Path, changes: list[FileChange]) -> None:
    """Check paths against the trusted checkout without following symlinks."""
    root = Path(root)
    for ch in changes:
        cur = root
        parts = ch.path.split("/")
        for depth, part in enumerate(parts):
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                if ch.kind != "add":
                    raise PatchRefused(
                        f"target missing in trusted checkout: {ch.path!r}"
                    ) from None
                break
            if stat.S_ISLNK(st.st_mode):
                raise PatchRefused(f"symlink in trusted checkout path: {ch.path!r}")
            last = depth == len(parts) - 1
            if last:
                if ch.kind == "add":
                    raise PatchRefused(f"added path already exists: {ch.path!r}")
                if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o111:
                    raise PatchRefused(
                        f"target is not a regular non-executable file: {ch.path!r}"
                    )
            elif not stat.S_ISDIR(st.st_mode):
                raise PatchRefused(f"parent is not a directory: {ch.path!r}")


def safe_git_env(home: Path) -> dict[str, str]:
    """Minimal environment: no user/system config, no inherited Git channels."""
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }


def apply_patch(root: Path, text: str, *, home: Path) -> list[FileChange]:
    """Gate, then apply to the trusted checkout's index and worktree."""
    changes = parse_patch(text)
    check_tree(root, changes)
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.symlinks=false",
        "apply",
        "--index",
        "--whitespace=nowarn",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        cwd=root,
        input=text.encode(),
        env=safe_git_env(home),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise PatchRefused(f"git apply failed with exit {proc.returncode}")
    return changes
