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
