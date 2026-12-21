"""commentable_lines follows hunk counts and LF-only records (gptme-contrib#3574)."""

from __future__ import annotations

from gptme_review.core import (
    added_lines,
    changed_paths,
    commentable_lines,
    rank_changed_paths_by_hunks,
    removed_lines,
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


def _next_file() -> str:
    return _diff("b.py", "@@ -1,1 +1,2 @@", [" p", "+q"])


def test_hunk_shorter_than_its_header_does_not_swallow_the_next_file():
    # Header claims 3 new lines; the body has 2. The next file's headers
    # must not be read as content of a.py (erbot on gptme-contrib#3609).
    diff = "\n".join([_diff("a.py", "@@ -1,2 +1,3 @@", [" a", "+b"]), _next_file()])
    assert commentable_lines(diff) == {"a.py": {1, 2}, "b.py": {1, 2}}
    assert added_lines(diff) == {"a.py": {2}, "b.py": {2}}
    assert removed_lines(diff) == {"a.py": set(), "b.py": set()}
    assert rank_changed_paths_by_hunks(diff) == ["a.py", "b.py"]


def test_overdrawn_counter_does_not_keep_hunk_mode_open():
    # More added lines than the header allows drives new_left negative,
    # which is truthy: the hunk must still end once both sides are used up.
    diff = "\n".join(
        [_diff("a.py", "@@ -1,2 +1,1 @@", ["+y", "+z", "-x", "-w"]), _next_file()]
    )
    assert commentable_lines(diff)["b.py"] == {1, 2}
    assert added_lines(diff)["b.py"] == {2}
    assert rank_changed_paths_by_hunks(diff) == ["a.py", "b.py"]


def test_crlf_header_does_not_leave_cr_in_path():
    diff = _diff("f.py", "@@ -1,1 +1,2 @@", [" a", "+b"]).replace("\n", "\r\n")
    assert commentable_lines(diff) == {"f.py": {1, 2}}
    assert added_lines(diff) == {"f.py": {2}}
    assert rank_changed_paths_by_hunks(diff) == ["f.py"]
    assert changed_paths(diff) == ["f.py"]


def test_next_hunk_header_ends_an_overcounted_hunk():
    # The first header claims one more new line than it has; the second
    # hunk must still be read at its own coordinates (AI review on #3635).
    diff = _diff(
        "a.py", "@@ -1,2 +1,3 @@", [" a", "+b", "@@ -10,1 +11,2 @@", " c", "+d"]
    )
    assert commentable_lines(diff) == {"a.py": {1, 2, 11, 12}}
    assert added_lines(diff) == {"a.py": {2, 12}}
    assert rank_changed_paths_by_hunks(diff) == ["a.py"]
    assert changed_paths(diff) == ["a.py"]
