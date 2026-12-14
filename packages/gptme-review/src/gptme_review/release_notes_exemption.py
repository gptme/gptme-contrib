"""Release-notes pages that the new-docs-page rule has nothing to judge on.

A stable gptme release is published by tag only, so its notes page reaches
master through a follow-up PR (gptme ``docs/contributing.rst``). That page is a
copy of the tag's file, optionally under one fixed front matter. Anything else
in it keeps the PR held (gptme/gptme#5510 waited ~5h on an exact copy).

The same follow-up also prepends a README News entry and sets master's version
to the release (gptme/gptme#5761, #5762). README.md is a spec-like doc, so the
whole PR was held on it. Erik approved waiving that hold (2026-12-07, "yes")
only when every file in the PR has the exact release-docs shape for the one
verified version; see :func:`release_docs_followup`.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection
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


# --- Release-docs follow-up (gptme/gptme#5761) ---
#
# Every file the follow-up may touch besides the verified notes page, mapped to
# the exact patch shape it must have. A file outside this map, or any shape
# that does not parse as expected, refuses the whole waiver.
_README = "README.md"
_CHANGELOG = "docs/changelog.rst"
_CHANGELOG_TEST = "tests/test_docs_changelog.py"
_NEWS_HEADING = " ## 📢 News"
# File -> the context lines that must directly precede its version swap: the
# version under [project] of that package, or the gptme entry of the lock.
_VERSION_FILES: dict[str, tuple[str, ...]] = {
    "pyproject.toml": (" [project]", ' name = "gptme"'),
    "packages/gptme-acp/pyproject.toml": (" [project]", ' name = "gptme-acp"'),
    "uv.lock": (" [[package]]", ' name = "gptme"'),
}
RELEASE_DOCS_FOLLOWUP_PATHS = frozenset(
    {_README, _CHANGELOG, _CHANGELOG_TEST, *_VERSION_FILES}
)
_OLD_VERSION_RE = re.compile(r'-version = "(\d+)\.(\d+)\.(\d+)"')


def is_release_docs_followup_path(path: str) -> bool:
    """A path the release-docs follow-up may touch (path check only)."""
    return path in RELEASE_DOCS_FOLLOWUP_PATHS or bool(_PAGE_RE.fullmatch(path))


def _hunks(patch: Any) -> list[list[str]] | None:
    """Hunk bodies of a unified diff patch; None when it does not parse.

    Only context, added and removed lines are accepted. A missing patch, text
    before the first hunk header, or a ``\\ No newline`` marker refuses.
    """
    if not isinstance(patch, str) or not patch:
        return None
    hunks: list[list[str]] = []
    for line in patch.split("\n"):
        if line.startswith("@@"):
            if not re.match(r"@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", line):
                return None
            hunks.append([])
        elif not hunks:
            return None
        elif line == "" or line[0] in " +-":
            hunks[-1].append(line)
        else:
            return None
    # A trailing newline leaves one empty string after the last line.
    if hunks and hunks[-1] and hunks[-1][-1] == "":
        hunks[-1].pop()
    return hunks or None


def _changed(hunks: list[list[str]]) -> list[str]:
    return [line for hunk in hunks for line in hunk if line[:1] in ("+", "-")]


def _changelog_ok(patch: Any, version: str) -> bool:
    """Only ``+   releases/vX.Y.Z.md`` added to the toctree, nothing removed."""
    hunks = _hunks(patch)
    return hunks is not None and _changed(hunks) == [f"+   releases/v{version}.md"]


def _version_swap_ok(patch: Any, version: str, header: tuple[str, ...]) -> bool:
    """One ``version = "<old>"`` line replaced by ``version = "X.Y.Z"``.

    The swap must sit directly under ``header`` (the package's ``[project]``
    table, or the ``gptme`` entry of the lock) and move the version forward.
    No other line of the file may change.
    """
    hunks = _hunks(patch)
    if hunks is None or len(_changed(hunks)) != 2:
        return False
    for hunk in hunks:
        for i, line in enumerate(hunk):
            if not line.startswith("-"):
                continue
            old = _OLD_VERSION_RE.fullmatch(line)
            new = tuple(int(part) for part in version.split("."))
            return (
                old is not None
                and tuple(int(part) for part in old.groups()) < new
                and i + 1 < len(hunk)
                and hunk[i + 1] == f'+version = "{version}"'
                and i >= len(header)
                and tuple(hunk[i - len(header) : i]) == header
            )
    return False


def _readme_news_ok(patch: Any, version: str) -> bool:
    """One bullet prepended at the top of README News, nothing removed.

    The first added line opens the bullet and links the release; any further
    added lines are indented continuation lines of it. Between the News
    heading and the bullet only blank context lines may sit. The prose itself
    is free text (Erik, 2026-12-07).
    """
    hunks = _hunks(patch)
    if hunks is None:
        return False
    changed = _changed(hunks)
    if not changed or any(line.startswith("-") for line in changed):
        return False
    with_additions = [hunk for hunk in hunks if any(ln[:1] == "+" for ln in hunk)]
    if len(with_additions) != 1:
        return False
    hunk = with_additions[0]
    first = next(i for i, line in enumerate(hunk) if line.startswith("+"))
    added = [line[1:] for line in hunk[first:] if line.startswith("+")]
    # Contiguous: the block of added lines has no context line inside it.
    if hunk[first : first + len(added)] != ["+" + line for line in added]:
        return False
    link = f"https://github.com/gptme/gptme/releases/tag/v{version})"
    if not added[0].startswith("- ") or link not in added[0]:
        return False
    if any(not line.startswith("  ") or not line.strip() for line in added[1:]):
        return False
    before = first - 1
    while before >= 0 and not hunk[before].strip():
        before -= 1
    return before >= 0 and hunk[before] == _NEWS_HEADING


def release_docs_followup(
    file_shapes: list[dict[str, Any]], verbatim_pages: Collection[str]
) -> tuple[str | None, str]:
    """The version of a provable release-docs follow-up PR, or why not.

    Returns ``(X.Y.Z, "")`` when the PR adds exactly one notes page, that page
    is in ``verbatim_pages`` (byte-identical to its tag, per
    :func:`verbatim_release_notes`), and every other file is one of the exact
    release-docs shapes for that same version. Otherwise ``(None, detail)``.
    """
    pages = [
        str(shape.get("path", ""))
        for shape in file_shapes
        if _PAGE_RE.fullmatch(str(shape.get("path", "")))
    ]
    if len(pages) != 1:
        return None, f"expected one release notes page, found {len(pages)}"
    page = pages[0]
    if page not in verbatim_pages or set(verbatim_pages) != {page}:
        return None, f"{page} is not verified identical to its tag"
    match = _PAGE_RE.fullmatch(page)
    assert match  # matched above
    version = match.group(1).removeprefix("v")

    seen: set[str] = set()
    for shape in file_shapes:
        path = str(shape.get("path", ""))
        if path in seen:
            return None, f"{path} listed twice"
        seen.add(path)
        if shape.get("previous_path"):
            return None, f"{path} is a rename"
        if path == page:
            if shape.get("status") != "added":
                return None, f"{page} is not a new page"
            continue
        if shape.get("status") != "modified":
            return None, f"{path} is {shape.get('status')!r}, not modified"
        patch = shape.get("patch")
        if path == _README:
            ok = _readme_news_ok(patch, version)
        elif path == _CHANGELOG:
            ok = _changelog_ok(patch, version)
        elif path in _VERSION_FILES:
            ok = _version_swap_ok(patch, version, _VERSION_FILES[path])
        elif path == _CHANGELOG_TEST:
            # A test file: self-mergeable in gptme/gptme without this waiver.
            ok = True
        else:
            return None, f"{path} is not part of a release-docs follow-up"
        if not ok:
            return None, f"{path} does not have the exact release-docs shape"
    return version, ""


def release_docs_waiver(
    file_shapes: list[dict[str, Any]], verbatim_pages: Collection[str]
) -> tuple[bool, str]:
    """Whether the README spec-doc hold is waived, and the gate warning to show."""
    version, why_not = release_docs_followup(file_shapes, verbatim_pages)
    if version is None:
        return False, f"Release-docs follow-up not proven: {why_not}"
    return True, (
        f"Release-docs follow-up for v{version}: README News entry, version "
        "bump and changelog entry match the exact release shape"
    )
