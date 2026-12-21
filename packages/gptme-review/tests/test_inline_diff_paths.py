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
