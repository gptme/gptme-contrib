"""Release-notes pages that the new-docs-page rule has nothing to judge on.

A stable gptme release is published by tag only, so its notes page reaches
master through a follow-up PR (gptme ``docs/contributing.rst``). That page is a
copy of the tag's file, optionally under one fixed front matter. Anything else
in it keeps the PR held (gptme/gptme#5510 waited ~5h on an exact copy).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Callable

_PAGE_RE = re.compile(r"docs/releases/(v\d+\.\d+\.\d+)\.md")
_FRONT_MATTER = b"---\naudience: user\n---\n\n"


def _git_blob_sha(data: bytes) -> str:
    header = b"blob %d\0" % len(data)
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def verbatim_release_notes(
    repo: str,
    head_sha: str,
    file_shapes: list[dict[str, Any]],
    *,
    read_text: Callable[[list[str]], str | None],
    read_bytes: Callable[[list[str]], bytes | None],
) -> set[str]:
    """Added ``docs/releases/vX.Y.Z.md`` pages byte-identical to tag ``vX.Y.Z``.

    ``read_text``/``read_bytes`` run ``gh`` and return None on failure. The head
    side is compared by git blob id from the directory listing at ``head_sha``,
    whose entry type also excludes a symlink to a matching file. A missing tag or
    a failed read verifies nothing.
    """
    pages: dict[str, str] = {}
    for shape in file_shapes:
        path = str(shape.get("path", ""))
        match = _PAGE_RE.fullmatch(path)
        if match and shape.get("status") == "added":
            pages[path] = match.group(1)
    if not pages or not head_sha:
        return set()

    listing = read_text(
        [
            "api",
            f"repos/{repo}/contents/docs/releases?ref={head_sha}",
            "--jq",
            '.[] | select(.type == "file") | "\\(.sha) \\(.path)"',
        ]
    )
    head_blobs: dict[str, str] = {}
    for line in (listing or "").splitlines():
        sha, _, path = line.partition(" ")
        head_blobs[path] = sha

    verified: set[str] = set()
    for path, tag in pages.items():
        if path not in head_blobs:
            continue
        notes = read_bytes(
            [
                "api",
                f"repos/{repo}/contents/{path}?ref=refs/tags/{tag}",
                "-H",
                "Accept: application/vnd.github.raw",
            ]
        )
        if notes and head_blobs[path] in (
            _git_blob_sha(notes),
            _git_blob_sha(_FRONT_MATTER + notes),
        ):
            verified.add(path)
    return verified
