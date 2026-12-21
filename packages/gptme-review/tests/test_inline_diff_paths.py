"""Inline anchors and touched paths must use Git's real filename bytes."""

import subprocess

import pytest
from gptme_review.core import (
    changed_paths,
    commentable_lines,
    rank_changed_paths_by_hunks,
)


@pytest.mark.parametrize(
    "path", ["src/é.py", "src/a b.py", "src/a\tb.py", 'src/a"b.py', "src/end .py "]
)
@pytest.mark.parametrize("operation", ["modify", "add", "delete"])
def test_inline_maps_decode_real_git_paths(tmp_path, path, operation):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    git("init", "-q")
    source = tmp_path / path
    source.parent.mkdir(parents=True)
    if operation != "add":
        source.write_text("old\n")
        git("add", ".")
    base = git("write-tree").strip()
    if operation == "delete":
        source.unlink()
    else:
        source.write_text("new\n")
    git("add", "-A")
    diff = git("-c", "core.quotePath=true", "diff", "--cached", base)
    assert changed_paths(diff) == [path]
    assert commentable_lines(diff) == ({} if operation == "delete" else {path: {1}})
    assert rank_changed_paths_by_hunks(diff) == (
        [] if operation == "delete" else [path]
    )


def test_inline_maps_keep_timestamp_dialect_support():
    diff = "--- a/é.py\t2026-01-01\n+++ b/é.py\t2026-01-02\n@@ -1 +1 @@\n-old\n+new\n"
    assert changed_paths(diff) == ["é.py"]
    assert commentable_lines(diff) == {"é.py": {1}}


def test_changed_paths_keeps_a_directory_literally_named_b():
    """`--- a/b/foo.py` is `b/foo.py`, not `foo.py` (#3572).

    Stripping both prefixes unconditionally turned every path under a
    directory named `b/` into a phantom path.
    """
    from gptme_review.core import changed_paths

    diff = (
        "diff --git a/b/foo.py b/b/foo.py\n"
        "--- a/b/foo.py\n"
        "+++ b/b/foo.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
        "diff --git a/b/gone.py b/b/gone.py\n"
        "--- a/b/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-gone\n"
    )
    assert changed_paths(diff) == ["b/foo.py", "b/gone.py"]


def test_changed_paths_ignores_header_lookalikes_inside_hunks(tmp_path):
    """A removed `-- x` or added `++ x` line is content, not a file header."""
    from gptme_review.core import changed_paths

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("init", "-q")
    (tmp_path / "q.sql").write_text("-- drop legacy table\nselect 1;\n")
    (tmp_path / "z.txt").write_text("old\n")
    git("add", "-A")
    base = git("write-tree").strip()
    (tmp_path / "q.sql").write_text("select 1;\n++ counter\n")
    (tmp_path / "z.txt").write_text("new\n")
    git("add", "-A")

    assert changed_paths(git("diff", "--cached", base)) == ["q.sql", "z.txt"]


def test_changed_paths_recovers_at_next_file_after_a_short_hunk():
    from gptme_review.core import changed_paths

    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,9 +1,9 @@\n-x\n+y\n"
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-x\n+y\n"
    )
    assert changed_paths(diff) == ["a.py", "b.py"]
