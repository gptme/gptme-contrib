"""commentable_lines follows hunk counts and LF-only records (gptme-contrib#3574)."""

from __future__ import annotations

from gptme_review.core import (
    added_lines,
    commentable_lines,
    rank_changed_paths_by_hunks,
)


def _diff(path: str, hunk: str, body: list[str]) -> str:
    return "\n".join(
        [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}", hunk, *body]
    )


def test_unicode_line_separator_does_not_shift_line_numbers():
    diff = _diff("f.md", "@@ -1,1 +1,3 @@", [" a", "+b\u2028 c", "+target"])
    assert commentable_lines(diff) == {"f.md": {1, 2, 3}}
    assert added_lines(diff) == {"f.md": {2, 3}}


def test_added_line_that_looks_like_a_header_stays_content():
    diff = _diff("f.py", "@@ -1,1 +1,3 @@", [" a", "+++ b/other.py", "+x"])
    assert commentable_lines(diff) == {"f.py": {1, 2, 3}}
    assert rank_changed_paths_by_hunks(diff) == ["f.py"]


def test_two_files_and_a_deletion():
    diff = "\n".join(
        [
            _diff("gone.py", "@@ -1,2 +0,0 @@", ["-x", "-y"]).replace(
                "+++ b/gone.py", "+++ /dev/null"
            ),
            _diff("k.py", "@@ -3,2 +3,3 @@", [" p", "-q", "+r", "+s"]),
        ]
    )
    assert commentable_lines(diff) == {"k.py": {3, 4, 5}}
    assert rank_changed_paths_by_hunks(diff) == ["k.py"]
